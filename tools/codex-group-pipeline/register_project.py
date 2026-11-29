"""Register real new-project inputs and a trusted adapter; never create review PASS.

Run with the controller stopped. Registration extends the frozen allowlist and
changes only the project configuration and toolchain pointer. It neither reads
login secrets nor submits a task, creates nodes or spends media credits.
"""
import argparse
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

from controller import WorkerLock,_atomic_json
import toolchain

REQUIRED_ROLES={'script','rules','asset_inventory','reading_record','continuity_ledger'}


def plain_path(value):
    p=Path(os.path.abspath(value))
    for item in (p,*p.parents):
        if item.exists() or item.is_symlink():
            info=item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info,'st_file_attributes',0)&0x400:raise ValueError('Link/reparse path refused')
    return p.resolve()


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for data in iter(lambda:stream.read(1024*1024),b''):h.update(data)
    return h.hexdigest()


def read(path):return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def validate_project(project):
    if project.get('schemaVersion')!=1 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}',project.get('project','')):
        raise ValueError('Use an actual unique technical project ID')
    if project.get('generateVideo') is not False or project.get('authorization')!={'writeVideoPrompt':True,'generateVideo':False}:
        raise ValueError('Scoped prompt-write authorization and generation off are required')
    for key in ('root','adapterPath'):
        value=project.get(key)
        if not isinstance(value,str) or not Path(value).is_absolute():raise ValueError('Actual absolute '+key+' required')
    root=plain_path(project['root']);adapter=plain_path(project['adapterPath'])
    if not root.is_dir() or not adapter.is_file() or adapter.suffix!='.py':raise ValueError('Actual project root and Python adapter required')
    platform=project.get('platform',{})
    if not platform.get('name') or not platform.get('canvasId'):raise ValueError('Actual project platform/canvas required')
    inputs=project.get('inputs')
    if not isinstance(inputs,list) or not REQUIRED_ROLES<={i.get('role') for i in inputs}:raise ValueError('Missing source/rules/assets/read record/continuity ledger')
    ids=set();paths=set()
    for row in inputs:
        if not row.get('id') or row['id'] in ids:raise ValueError('Duplicate/missing input ID')
        ids.add(row['id'])
        if not isinstance(row.get('path'),str) or not Path(row['path']).is_absolute():raise ValueError('Input must be an actual absolute path')
        p=plain_path(row['path'])
        if not p.is_file() or p in paths or sha(p)!=row.get('sha256'):raise ValueError('Input missing, duplicated or changed: '+str(p))
        paths.add(p)
    # These hashes establish versions only; Codex and Ant still perform real reading/semantic review.
    for value in project.get('toolFiles',[]):
        if not Path(value).is_absolute() or not plain_path(value).is_file():raise ValueError('Invalid additional adapter tool file')
    return project


def register(config_path,project_path):
    config_path=plain_path(config_path);config=read(config_path);project=validate_project(read(project_path))
    state=plain_path(config['stateDir']);state.mkdir(parents=True,exist_ok=True)
    with WorkerLock(state/'worker.lock'),WorkerLock(state/'enqueue.lock'):
        for p in (state/'jobs').glob('*.json'):
            item=read(p)
            if item.get('stage') not in ('DONE','BLOCKED','NEEDS_REPAIR') or item.get('writeResultUnknown'):
                raise ValueError('Resolve active/unknown jobs before registration')
        old_lock=plain_path(config['toolchainManifest']);check=toolchain.verify(old_lock)
        if not check['eligible']:raise ValueError('Current frozen toolchain changed; verify/deploy a new release first')
        destination=plain_path(config['projectsDir'])/(project['project']+'.json')
        if destination.exists():raise ValueError('Project ID exists; version existing project explicitly instead')
        files=[Path(row['path']) for row in read(old_lock)['files']]
        files += [plain_path(project['adapterPath']),destination,*[plain_path(v) for v in project.get('toolFiles',[])]]
        files=list(dict.fromkeys(files))
        new_lock=old_lock.parent/('toolchain-lock-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]+'.json')
        old_config=config_path.read_bytes()
        try:
            _atomic_json(destination,project,exclusive=True)
            config['toolchainManifest']=str(new_lock);_atomic_json(config_path,config)
            result=toolchain.freeze(new_lock,files)
            if not result['eligible']:raise ValueError(str(result['errors']))
        except BaseException:
            config_path.write_bytes(old_config)
            if destination.exists():destination.unlink()
            raise
    return {'registered':project['project'],'projectPath':str(destination),'toolchainManifest':str(new_lock),
            'queued':False,'antigravityPass':False,'nodeWritten':False,'generateVideo':False,
            'next':'Use the actual project adapter preflight, then enqueue immutable group jobs with all input hashes as dependencies.'}


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--config',required=True);p.add_argument('--project',required=True)
    p.add_argument('--check-only',action='store_true');a=p.parse_args()
    try:
        result={'validProjectInputs':True,'registered':False} if a.check_only and validate_project(read(a.project)) else register(a.config,a.project)
        print(json.dumps(result,ensure_ascii=False))
    except Exception as error:
        print(json.dumps({'eligible':False,'error':str(error),'generateVideo':False},ensure_ascii=False));raise SystemExit(2)
