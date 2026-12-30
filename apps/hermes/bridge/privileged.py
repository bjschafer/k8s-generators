"""Operations invoked only after a one-use approval, never by the HTTP handler."""

import re
from datetime import UTC, datetime, timedelta

import everyday
import mail
from common import ApiError, env, need, request

ALERTS = 'http://vmalertmanager-metrics.metrics.svc.cluster.local:9093/api/v2'
# Use each application's own restart operation. No Kubernetes write permission.
RESTART = {'sonarr': (8989, 'v3'), 'radarr': (7878, 'v3'), 'lidarr': (8686, 'v1')}


def restart_app(args):
    app = args.get('app')
    need(set(args) == {'app'} and isinstance(app, str) and app in RESTART, 'Choose sonarr, radarr or lidarr')
    port, version = RESTART[app]
    host = f'{app}.media.svc.cluster.local:{port}'
    request(f'http://{host}/api/{version}/system/restart', method='POST',
            headers={'X-Api-Key': env(f'{app.upper()}_API_KEY')}, raw=True)
    return {'restart_requested': app}


def silence_alert(args):
    need(set(args) == {'labels', 'minutes', 'reason'}, 'Provide labels, minutes and reason')
    labels, minutes, reason = args['labels'], args['minutes'], args['reason']
    need(isinstance(labels, dict) and labels.get('alertname') and
         all(isinstance(v, str) and v for v in labels.values()), 'Full nonempty alert labels required')
    need(type(minutes) is int and 1 <= minutes <= 120, 'Choose 1 to 120 minutes')
    need(isinstance(reason, str) and 0 < len(reason.strip()) <= 200, 'Reason required')
    alerts = request(f'{ALERTS}/alerts?active=true&silenced=false&inhibited=false&unprocessed=false')
    matches = [a['labels'] for a in alerts if labels.items() <= a['labels'].items()]
    if matches != [labels]:
        raise ApiError(409, 'Labels must match exactly one currently active alert in full')
    now = datetime.now(UTC)
    return request(f'{ALERTS}/silences', method='POST', data={
        'matchers': [{'name': k, 'value': v, 'isRegex': False, 'isEqual': True} for k, v in labels.items()],
        'startsAt': now.isoformat(), 'endsAt': (now + timedelta(minutes=minutes)).isoformat(),
        'createdBy': 'hermes', 'comment': reason,
    })


def retry_ci(args):
    need(set(args) == {'provider', 'project', 'run', 'sha'}, 'Provide provider, project, run and sha')
    provider, project, run, sha = (args[k] for k in ('provider', 'project', 'run', 'sha'))
    need(type(run) is int and run > 0, 'Positive run ID required')
    need(isinstance(sha, str) and re.fullmatch('[a-f0-9]{40}', sha), 'Full commit SHA required')
    if provider == 'github':
        need(isinstance(project, str) and re.fullmatch(r'bjschafer/[A-Za-z0-9_-][A-Za-z0-9._-]*', project),
             'Expected bjschafer/repo')
        url = f'https://api.github.com/repos/{project}/actions/runs/{run}'
        headers = {'Authorization': 'Bearer ' + env('GITHUB_RETRY_TOKEN')}
        current = request(url, headers=headers)
        failed = current['head_sha'] == sha and current['conclusion'] == 'failure'
        endpoint = 'rerun-failed-jobs'
    else:
        need(provider == 'gitlab' and type(project) is int and project > 0, 'Expected GitLab project ID')
        url = f'https://gitlab.cmdcentral.xyz/api/v4/projects/{project}/pipelines/{run}'
        headers = {'PRIVATE-TOKEN': env('GITLAB_RETRY_TOKEN')}
        current = request(url, headers=headers)
        failed = current['sha'] == sha and current['status'] == 'failed'
        endpoint = 'retry'
    if not failed:
        raise ApiError(409, 'Not a failed run on the approved commit')
    request(f'{url}/{endpoint}', method='POST', headers=headers, raw=True)
    return {'retry_requested': run, 'url': current.get('web_url') or current.get('html_url')}


ACTIONS = {
    **everyday.PRIVILEGED,
    **mail.PRIVILEGED,
    'restart_app': restart_app,
    'silence_alert': silence_alert,
    'retry_ci': retry_ci,
}
