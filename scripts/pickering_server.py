"""Operations for the existing, user-authorized EnerZen home server.

Never print environment values or private credentials. SSH uses the existing key.
"""
from __future__ import annotations
import argparse
import subprocess

HOST = "aaravmodi@100.76.57.23"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
       "-o", "StrictHostKeyChecking=yes", HOST]

def remote(script: str) -> None:
    subprocess.run(SSH + ["python3 -"], input=script, text=True, check=True)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["inspect"])
    args = parser.parse_args()
    if args.action == "inspect":
        remote('''import json, pathlib, subprocess
p=pathlib.Path('/home/aaravmodi/projects/enerzen')
print('deployment', p, 'exists', p.exists())
for name in ['enerzen-api-1','enerzen-web-1']:
 d=json.loads(subprocess.check_output(['docker','inspect',name]))[0]
 print(name, 'labels',d['Config'].get('Labels'), 'ports',d['NetworkSettings']['Ports'])
 print('configured_env_names', [e.split('=',1)[0] for e in d['Config'].get('Env',[]) if any(k in e.split('=',1)[0] for k in ['MAPBOX','TAILSCALE','API_URL'])])
 print('mounts',d.get('Mounts',[]))
for f in [p/'.env',p/'web/.env.local']:
 if f.exists():
  print(str(f), 'configured_keys', [line.split('=',1)[0] for line in f.read_text().splitlines() if '=' in line and not line.startswith('#')])
print(subprocess.run(['git','status','--short'],cwd=p,capture_output=True,text=True).stdout)
''')

if __name__ == "__main__":
    main()
