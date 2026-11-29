"""Read-only deployment readiness. Never echoes credentials or private CLI payloads."""
import argparse
from datetime import datetime,timezone
import json
from pathlib import Path
import subprocess
import sys

import toolchain


def check(config_path):
    config=json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
    checks={}
    frozen=toolchain.verify(Path(config['toolchainManifest']))
    checks['toolchain']={'eligible':frozen['eligible'],'errors':frozen.get('errors',[]),'fileCount':frozen.get('fileCount')}
    def command(name,args,predicate):
        try:
            p=subprocess.run(args,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=25,
                creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            checks[name]={'eligible':p.returncode==0 and predicate(p),'exitCode':p.returncode}
        except (OSError,subprocess.TimeoutExpired) as e:
            checks[name]={'eligible':False,'error':type(e).__name__}
    command('codexLogin',[config['codexExecutable'],'login','status'],
            lambda p:'Logged in' in p.stdout+p.stderr)
    command('codexVersion',[config['codexExecutable'],'--version'],lambda p:'codex-cli' in p.stdout)
    command('dreaminaLogin',[config['dreaminaExecutable'],'auth','status'],
            lambda p:json.loads(p.stdout).get('data',{}).get('loggedIn') is True)
    # Watcher health is based on an actual local status command, not directory existence.
    command('antWatcher',[config['pythonExecutable'],'-X','utf8','-B','D:/cd with ant/bridge/antigravity_bridge.py',
                         '--config','D:/cd with ant/bridge/bridge_config.json','--status'],
            lambda p:json.loads(p.stdout).get('healthy') is True)
    result={'checkedAt':datetime.now(timezone.utc).isoformat(),'eligible':all(v['eligible'] for v in checks.values()),
            'checks':checks,'generateVideo':False,'semanticReviewPerformed':False}
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config',required=True)
    args=parser.parse_args()
    try: result=check(args.config)
    except Exception as error: result={'eligible':False,'error':str(error),'generateVideo':False}
    print(json.dumps(result,ensure_ascii=False));raise SystemExit(0 if result['eligible'] else 2)
