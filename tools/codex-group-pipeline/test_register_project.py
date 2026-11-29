import json
import tempfile
import unittest
from pathlib import Path
import register_project as r
import toolchain


class ProjectRegistrationTests(unittest.TestCase):
    def fixture(self,base):
        adapter=base/'adapter.py';adapter.write_text('def step(*args): return {}\n')
        inputs=[]
        for role in sorted(r.REQUIRED_ROLES):
            p=base/(role+'.txt');p.write_text('actual '+role)
            inputs.append({'id':role,'role':role,'path':str(p),'sha256':r.sha(p)})
        return {'schemaVersion':1,'project':'new-project','root':str(base),'adapterPath':str(adapter),
          'platform':{'name':'dreamina','canvasId':'actual-canvas'},'inputs':inputs,
          'authorization':{'writeVideoPrompt':True,'generateVideo':False},'generateVideo':False}

    def test_actual_inputs_and_adapter_are_required(self):
        with tempfile.TemporaryDirectory() as d:
            p=self.fixture(Path(d));self.assertEqual(r.validate_project(p)['project'],'new-project')

    def test_example_is_not_registrable(self):
        with self.assertRaises(ValueError): r.validate_project({'schemaVersion':1,'project':'<project>'})

    def test_changed_input_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=self.fixture(Path(d));Path(p['inputs'][0]['path']).write_text('changed')
            with self.assertRaises(ValueError): r.validate_project(p)

    def test_missing_evidence_or_generation_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=self.fixture(Path(d));p['inputs'].pop()
            with self.assertRaises(ValueError): r.validate_project(p)
            p=self.fixture(Path(d));p['generateVideo']=True
            with self.assertRaises(ValueError): r.validate_project(p)

    def test_project_specific_example_cannot_silently_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            p=self.fixture(Path(d));p.pop('adapterPath')
            with self.assertRaises(ValueError): r.validate_project(p)

    def test_registration_extends_freeze_but_never_enqueues(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d).resolve();state=base/'state';state.mkdir();projects=base/'projects';projects.mkdir()
            source=base/'new-project.json';source.write_text(json.dumps(self.fixture(base)))
            config=base/'config.json';lock=base/'old-lock.json'
            config.write_text(json.dumps({'stateDir':str(state),'projectsDir':str(projects),'toolchainManifest':str(lock)}))
            toolchain.freeze(lock,[config])
            result=r.register(config,source)
            self.assertFalse(result['queued']);self.assertFalse(result['nodeWritten']);self.assertFalse(result['antigravityPass'])
            self.assertTrue(toolchain.verify(Path(result['toolchainManifest']))['eligible'])
            self.assertEqual(json.loads(config.read_text())['toolchainManifest'],result['toolchainManifest'])
            with self.assertRaises(ValueError):r.register(config,source)


if __name__=='__main__':unittest.main()
