"""Live PostgreSQL/API replica acceptance; restores the pilot's original labels."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
import httpx

headers = {'Authorization': 'Bearer ' + os.environ['PLATFORM_CONTROL_TOKEN']}
clients = [httpx.Client(base_url='http://127.0.0.1:' + str(port), headers=headers, timeout=15, trust_env=False) for port in (8000, 8001)]
try:
    for client in clients:
        deadline = time.monotonic() + 30
        while True:
            try:
                client.get('/readyz').raise_for_status()
                break
            except httpx.HTTPError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.2)
    inventory = clients[0].get('/api/v1/vps').json()['entities']['vps']
    host = next(h for h in inventory.values() if h['name'] == os.environ.get('PLATFORM_REPLICA_HOST', 'pilot-vps'))
    path = '/api/v1/vps/' + host['id']
    agents = [c.get(path + '/agent').json() for c in clients]
    assert agents[0]['id'] == agents[1]['id']
    original = host['labels']
    revision = host['revision']
    def patch(index):
        return clients[index].patch(path, json={'labels': {**original, 'replica-check': str(index)}}, headers={'If-Match': '"' + str(revision) + '"'})
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(patch, (0, 1)))
    try:
        assert sorted(r.status_code for r in responses) == [200, 412], [r.text for r in responses]
    finally:
        current = clients[0].get(path).json()['entities']['vps'][host['id']]
        restored = clients[0].patch(path, json={'labels': original}, headers={'If-Match': '"' + str(current['revision']) + '"'})
        restored.raise_for_status()
    config = clients[1].get(path + '/configuration').json()
    assert config['desiredGeneration'] == config['appliedGeneration'] > 0
    assert len(clients[1].get(path + '/configuration-versions').json()['items']) > 1
    operation = clients[1].get('/api/v1/operations/' + os.environ['PLATFORM_PILOT_EXPECT_OPERATION'])
    operation.raise_for_status()
    assert next(iter(operation.json()['entities']['operations'].values()))['status'] == 'succeeded'
    print(json.dumps({'sharedAgentIdentity': True, 'conflictingPatchOneWinner': True,
                      'labelsRestored': True, 'configurationHistoryAfterRestart': True,
                      'operationAfterRestart': True}))
finally:
    for client in clients:
        client.close()
