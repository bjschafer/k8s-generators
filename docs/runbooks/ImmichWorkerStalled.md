# ImmichWorkerStalled

The `immich-microservices` worker says it's running a job, but it hasn't touched its database or storage in 45
minutes. Everything queued behind that job is stuck too: integrity checks, thumbnails, face detection, library scans,
and any "delete all" you clicked in the admin UI.

The pod looks perfectly healthy. Liveness only checks the metrics port, and that's still up.

## Likely cause: a CNPG failover

When the immich Postgres primary fails over, the worker can lose its whole connection pool without noticing. The job
that was mid-query waits forever, the pod holds no connections to the new primary, and nothing ever times out. On
2026-12-17 this sat from 03:31 to 04:29 UTC until someone restarted the pod by hand.

So check first whether the database moved recently. `CNPGInstanceRestarted` probably fired too:

```sh
kubectl -n postgres get cluster immich
kubectl -n postgres get pod -l cnpg.io/cluster=immich -L cnpg.io/instanceRole
```

## Confirm it's stuck

The logs stop mid-job. The last useful line is usually `Processing batch of ...` with nothing after it:

```sh
kubectl -n immich logs deploy/immich-microservices --since=2h | grep -vE 'DEBUG|VERBOSE' | tail -20
```

The worker has no connections to the current primary:

```sh
W=$(kubectl -n immich get pod -l app.kubernetes.io/component=microservices -o jsonpath='{.items[0].status.podIP}')
P=$(kubectl -n postgres get cluster immich -o jsonpath='{.status.currentPrimary}')
kubectl -n postgres exec $P -c postgres -- psql -XAt -d immich -c "select count(*) from pg_stat_activity where client_addr = '$W'"
```

Zero means it's wedged. A healthy worker keeps a few idle connections open.

And the queue shows a job that has been active since around the time of the failover:

```sh
kubectl -n immich exec immich-valkey-master-0 -- sh -c 'export REDISCLI_AUTH=$VALKEY_PASSWORD
for q in $(valkey-cli --scan --pattern "immich_bull:*:meta" | cut -d: -f2); do
  a=$(valkey-cli llen immich_bull:$q:active); w=$(valkey-cli llen immich_bull:$q:wait)
  if [ "$a$w" != "00" ]; then echo "$q active=$a wait=$w"; fi
done'
```

## Fix

Delete the pod. The ReplicaSet makes a new one with the same spec, so ArgoCD has nothing to revert. BullMQ notices
the old job stalled, puts it back in the queue, and the rest of the queue starts moving again within a minute or two:

```sh
kubectl -n immich delete pod -l app.kubernetes.io/component=microservices
```

Don't use `kubectl rollout restart`. It writes an annotation into the Deployment, and ArgoCD's selfHeal would then
restart the pod a second time to undo it.

## When it isn't a failover

The alert can't tell a hung job from one that's just slow without touching anything. The realistic case is a single
very long video transcode while nothing else is queued. Then ffmpeg is busy, and the pod's CPU shows it
(`kubectl -n immich top pod`). If it's working, leave it alone.

If the database hasn't moved and the pod is idle, the job is stuck on something else, probably the NFS mount at
`/usr/src/app/upload`. Check that the mount still answers before restarting, or the new pod will hang the same way:

```sh
kubectl -n immich exec deploy/immich-microservices -- timeout 10 ls /usr/src/app/upload
```

## After it's moving again

If the integrity scan was stuck, its leftover batches run once the worker comes back. Batches queued before a cleanup
can create reports for files that have just been deleted. The next night's run sees those files are gone and drops
the reports, so you don't need to do anything.

_Drafted by Claude from the 2026-12-17 investigation._
