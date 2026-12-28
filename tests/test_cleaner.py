"""All data, including HOME and the stub CLI, lives in an isolated temporary tree."""
import contextlib
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

SCRIPTS = Path(__file__).resolve().parents[1]/'skills/codex-cleaner/scripts'
sys.path.insert(0,str(SCRIPTS))
import cleaner
import storage

STUB = r'''#!/usr/bin/env python3
import sys, os, sqlite3
from pathlib import Path
h=Path(os.environ["CODEX_HOME"])
assert (h.parent/'isolated-test').is_file()
if sys.argv[1:]==['delete','--help']:
    if (h/'change-at-enable').exists():
        with sqlite3.connect(h/'state_5.sqlite') as db:
            db.execute('UPDATE threads SET archived=1, archived_at=1 WHERE archived=0')
    print('codex delete --force')
    sys.exit()
assert sys.argv[1:3]==['delete','--force']
i=sys.argv[3]
with sqlite3.connect(h/'state_5.sqlite') as db:
    row=db.execute('select rollout_path,archived from threads where id=?',(i,)).fetchone()
    assert row and row[1]==1
    if (h/'fail').exists():
        sys.exit(1)
    if (h/'noop').exists():
        sys.exit(0)
    if (h/'update-history').exists():
        (h/'history.jsonl').write_text((h/'history.jsonl').read_text().replace("old", "new"))
    if (h/'add-marker').exists():
        cwd=Path(db.execute('SELECT cwd FROM threads WHERE id=?',(i,)).fetchone()[0])
        (cwd/'.codex-keep').touch()
    p=Path(row[0])
    assert p.parent==h/'archived_sessions'
    (p if p.exists() else Path(str(p)+'.zst')).unlink()
    db.execute('delete from threads where id=?',(i,))
'''


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base/'.codex'
        self.home.mkdir()
        (self.base/'isolated-test').touch()
        self.cli = self.base/'codex'
        self.cli.write_text(STUB, encoding='utf8')
        self.cli.chmod(0o700)
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.base), CODEX_HOME=str(self.home),
                        CODEX_APP_RUNTIME_CLI_PATH=str(self.cli),PYTHONDONTWRITEBYTECODE='1')
        self.db = self.home/'state_5.sqlite'
        self.sql('CREATE TABLE threads(id TEXT PRIMARY KEY, cwd TEXT, archived INTEGER, archived_at INTEGER,'
                 'rollout_path TEXT,is_pinned INTEGER, title TEXT, project_id TEXT)')
        self.sql('CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT)')

    def sql(self,q,*args):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(q,args).fetchall()
            conn.commit()
            return rows

    def invoke(self,*args,code=0):
        p = subprocess.run([sys.executable,'-B',str(SCRIPTS/'cleaner.py'), *args],
                           text=True,env=self.env,cwd=self.base,capture_output=True,timeout=20)
        self.assertEqual(p.returncode,code,p.stderr+p.stdout)
        return json.loads(p.stdout) if p.stdout else {}

    def apply(self,*args,code=0):
        preview=self.invoke(*args)
        self.assertTrue(preview['apply_token'])
        return self.invoke(*args,'--apply',preview['apply_token'],code=code)

    def new(self,active=False,compressed=False,age=0,cwd=None):
        i=str(uuid.uuid4())
        cwd = cwd or self.base/'external'/i
        cwd.mkdir(parents=True,exist_ok=True)
        root=self.home/('sessions' if active else 'archived_sessions')
        root.mkdir(exist_ok=True)
        p=root/('rollout-2026-09-21T12-00-00-'+i+'.jsonl')
        (Path(str(p)+'.zst') if compressed else p).write_bytes(b'fixture')
        self.sql('INSERT INTO threads VALUES(?,?,?,?,?,?,?,?)',i,str(cwd),int(not active),
                 None if active else int(time.time())-age,str(p),0,'private title',None)
        return i

    def scope(self,i):
        p=self.home/'generated_images'/i/'a.png'
        p.parent.mkdir(parents=True)
        p.write_bytes(b'sample')
        return p

    def workspace(self):
        d=self.base/'Documents/Codex/2026-12-20/demo'
        (d/'work').mkdir(parents=True)
        (d/'outputs').mkdir()
        (d/'outputs/example.txt').write_text('important')
        return d

    def exists(self,i):
        return bool(self.sql('select id from threads where id=?',i))

    def test_preview_preserves_data_and_hides_titles(self):
        i=self.new()
        self.assertNotIn('private title',str(self.invoke('scan')))
        self.assertIn('private title',str(self.invoke('scan','--titles')))
        self.assertTrue(self.invoke('clean','--id',i)['apply_token'])
        self.assertFalse((self.home/'cleaner-v1').exists())
        self.assertTrue(self.exists(i))

    def test_uuid_only_and_active_excluded(self):
        i=self.new(active=True)
        self.assertIsNone(self.invoke('clean','--id',i)['apply_token'])
        self.invoke('clean','--id','private title',code=2)
        self.assertTrue(self.exists(i))

    def test_archived_threshold_compressed_and_pinned(self):
        keep=self.new()
        old=self.new(compressed=True,age=31*86400)
        pin=self.new(age=40*86400)
        self.sql('update threads set is_pinned=1 where id=?',pin)
        self.apply('clean','--all','--days','30')
        self.assertTrue(self.exists(keep) and self.exists(pin))
        self.assertFalse(self.exists(old))

    def test_restore_invalidates_plan(self):
        i=self.new()
        args=['clean','--id',i]
        key=self.invoke(*args)['apply_token']
        self.sql('update threads set archived=0 where id=?',i)
        self.invoke(*args,'--apply',key,code=2)
        self.assertTrue(self.exists(i))

    def test_linked_thread(self):
        i=self.new()
        self.sql('insert into thread_spawn_edges values(?,?)',i,self.new(active=True))
        self.assertIsNone(self.invoke('clean','--id',i)['apply_token'])

    def test_new_file_invalidates_plan(self):
        i=self.new()
        args=['clean','--id',i,'--scope','full']
        key=self.invoke(*args)['apply_token']
        p=self.scope(i)
        self.invoke(*args,'--apply',key,code=2)
        self.assertTrue(self.exists(i) and p.exists())

    def test_chat_history_exact_only(self):
        i=self.new()
        other=self.new(active=True)
        image=self.scope(i)
        h=self.home/'history.jsonl'
        original=json.dumps({'session_id':other,'text':i})+'\nnot-json\n'
        h.write_text(original+json.dumps({'session_id':i,'text':'sample'})+'\n')
        self.apply('clean','--id',i)
        self.assertEqual(h.read_text(),original)
        self.assertTrue(image.exists() and self.exists(other))

    def test_moved_copy_and_external_cwd_survive(self):
        i=self.new()
        image=self.scope(i)
        outside=self.base/'external'/i/'kept.png'
        outside.write_bytes(image.read_bytes())
        self.apply('clean','--id',i,'--scope','task')
        self.assertFalse(image.exists())
        self.assertEqual(outside.read_bytes(),b'sample')

    def test_task_unique(self):
        d=self.workspace()
        i=self.new(cwd=d)
        self.apply('clean','--id',i,'--scope','task')
        self.assertFalse((d/'outputs/example.txt').exists())

    def test_shared_task_kept_across_batch(self):
        d=self.workspace()
        for _ in range(2):
            self.new(cwd=d)
        self.apply('clean','--all','--scope','task')
        self.assertTrue((d/'outputs/example.txt').exists())

    def test_marker_prevents_task(self):
        d=self.workspace()
        i=self.new(cwd=d)
        (d/'work/.git').mkdir()
        self.assertIsNone(self.invoke('clean','--id',i,'--scope','task')['apply_token'])
        self.assertTrue((d/'outputs/example.txt').exists())

    def test_protect_unprotect_and_moved_files(self):
        i=self.new()
        self.invoke('protect','--id',i)
        self.assertIsNone(self.invoke('clean','--id',i)['apply_token'])
        self.invoke('unprotect','--id',i)
        p=self.scope(i)
        self.invoke('protect','--path',str(p))
        self.assertIsNone(self.invoke('clean','--id',i,'--scope','full')['apply_token'])
        self.assertTrue(self.exists(i) and p.exists())

    def test_foreign_path_symlink_and_hardlink(self):
        i=self.new()
        q=self.base/'safe'
        q.write_text('keep')
        p=self.scope(i)
        p.unlink()
        p.symlink_to(q)
        self.assertIsNone(self.invoke('clean','--id',i,'--scope','full')['apply_token'])
        p.unlink()
        os.link(q,p)
        self.assertIsNone(self.invoke('clean','--id',i,'--scope','full')['apply_token'])
        self.sql('update threads set rollout_path=? where id=?',str(q),i)
        self.assertIsNone(self.invoke('clean','--id',i)['apply_token'])
        self.assertEqual(q.read_text(),'keep')

    def test_ambiguous_db(self):
        self.new()
        (self.home/'state_6.sqlite').touch()
        self.invoke('clean','--all',code=2)

    def test_native_failure_keeps_assets(self):
        i=self.new()
        image=self.scope(i)
        (self.home/'fail').touch()
        r=self.apply('clean','--id',i,'--scope','full',code=3)
        self.assertEqual(r['results'][0]['result'],'verify-needed')
        self.assertTrue(image.exists() and self.exists(i))

    def test_remaining_sql_rows_halt_cleanup(self):
        i=self.new()
        image=self.scope(i)
        with contextlib.closing(sqlite3.connect(self.home/'thread_history_1.sqlite')) as d:
            d.execute('create table thread_items(thread_id text)')
            d.execute('insert into thread_items values(?)',(i,))
            d.commit()
        self.apply('clean','--id',i,'--scope','full',code=3)
        self.assertTrue(image.exists())

    def test_auto_excludes_old_and_stop_restores_normal(self):
        old=self.new()
        self.apply('auto-on','--scope','task')
        d=self.workspace()
        new=self.new(cwd=d)
        outside=self.base/'keep.txt'
        outside.write_text('important')
        self.invoke('watch','--once')
        self.assertTrue(self.exists(old) and outside.exists())
        self.assertFalse(self.exists(new) or (d/'outputs/example.txt').exists())
        self.invoke('auto-off')
        self.assertFalse(self.invoke('status')['armed'])
        last=self.new()
        self.invoke('watch','--once',code=2)
        self.assertTrue(self.exists(last))

    def test_delay_and_cancel(self):
        self.apply('auto-on','--delay','3600')
        i=self.new()
        self.invoke('watch','--once')
        self.assertTrue(self.exists(i))
        self.sql('update threads set archived=0 where id=?',i)
        self.invoke('watch','--once')
        self.assertTrue(self.exists(i))

    def test_auto_not_retried_when_protection_removed(self):
        self.apply('auto-on')
        i=self.new()
        self.invoke('protect','--id',i)
        self.invoke('watch','--once')
        self.invoke('unprotect','--id',i)
        self.invoke('watch','--once')
        self.assertTrue(self.exists(i))

    def test_mass_archives_pause(self):
        self.apply('auto-on')
        ids=[self.new() for _ in range(11)]
        self.invoke('watch','--once',code=2)
        self.assertTrue(self.invoke('status')['last']['paused'])
        self.assertTrue(all(self.exists(i) for i in ids))

    def test_failed_auto_stops(self):
        self.apply('auto-on')
        self.new()
        (self.home/'noop').touch()
        self.invoke('watch','--once',code=3)
        self.assertTrue(self.invoke('status')['last']['paused'])
        self.invoke('watch','--once',code=2)

    def test_launch_agent_schema_without_installing(self):
        with patch.dict(os.environ,self.env,clear=True):
            obj=plistlib.loads(plistlib.dumps(cleaner.mac_plist(self.home)))
        self.assertEqual(obj['ProgramArguments'][-2:],['watch','--once'])
        self.assertEqual(obj['WatchPaths'],[str(self.home/'archived_sessions')])

    def test_cache_limits(self):
        root=self.base/'fixture-cache'
        d=root/'Cache/Cache_Data'
        d.mkdir(parents=True)
        p=d/('b'*16+'_0')
        p.touch()
        (d/'important.pdf').write_bytes(b'keep')
        self.assertFalse(cleaner.cache_items(root,7,{'paths':[]}))
        os.utime(p,(1,1))
        self.assertEqual(list(cleaner.cache_items(root,7,{'paths':[]})),[p])
        self.assertFalse(cleaner.cache_items(root,7,{'paths':[str(d)]}))


    def test_work_scope_preserves_outputs(self):
        d=self.workspace()
        (d/'work/tmp').touch()
        i=self.new(cwd=d)
        self.apply('clean','--id',i,'--scope','work')
        self.assertTrue((d/'outputs/example.txt').exists())
        self.assertFalse((d/'work/tmp').exists())

    def test_case_and_unicode_protection(self):
        d=self.workspace()
        i=self.new(cwd=d)
        self.invoke('protect','--path',str(d.parent/'DEMO/OUTPUTS/EXAMPLE.TXT'))
        self.assertFalse(self.invoke('clean','--id',i,'--scope','task')['preview'])
        self.assertTrue(storage.overlap(d/'作品/Caf\u00e9',d/'作品/CAFE\u0301/output'))

    def test_nested_shared_path_in_later_tick(self):
        d=self.workspace()
        self.apply('auto-on','--scope','task')
        a=self.new(cwd=d)
        b=self.new(cwd=d/'outputs')
        self.sql('update threads set archived=0 where id=?',a)
        self.invoke('watch','--once')
        self.assertFalse(self.exists(b))
        self.sql('update threads set archived=1 where id=?',a)
        self.invoke('watch','--once')
        self.assertTrue((d/'outputs/example.txt').exists())

    def test_safeguard_appears_during_deletion(self):
        d=self.workspace()
        i=self.new(cwd=d)
        (self.home/'add-marker').touch()
        result=self.apply('clean','--id',i,'--scope','task',code=3)
        self.assertEqual(result['results'][0]['result'],'verify-needed')
        self.assertTrue((d/'outputs/example.txt').exists())

    def test_archive_during_arming_is_excluded(self):
        i=self.new(active=True)
        (self.home/'change-at-enable').touch()
        self.apply('auto-on',code=2)
        self.assertFalse(self.invoke('status')['armed'])
        self.assertTrue(self.exists(i))

    def test_off_works_even_for_invalid_config(self):
        self.apply('auto-on')
        (self.home/'cleaner-v1/auto.json').write_bytes(b'{')
        self.invoke('auto-off')
        self.assertFalse(self.invoke('status')['armed'])

    def test_never_delete_a_live_session(self):
        i=self.new()
        self.env['CODEX_THREAD_ID']=i
        self.assertFalse(self.invoke('clean','--id',i)['preview'])

    def test_changed_cli_index_fails_closed(self):
        self.apply('auto-on')
        i=self.new()
        copy=self.db.with_suffix('.copy')
        copy.write_bytes(self.db.read_bytes())
        copy.replace(self.db)
        self.invoke('watch','--once',code=2)
        self.assertTrue(self.exists(i))


    def test_redacted_scan_contains_only_metrics(self):
        i=self.new()
        self.scope(i)
        result=self.invoke('scan','--scope','full','--redact')
        self.assertEqual([result['eligible'],result['extra_files']],[1,1])
        for x in (i,str(self.base),'private title','roots','apply_token','archived_at'):
            self.assertNotIn(x,json.dumps(result))

    def test_changed_same_length_input_invalidates_preview(self):
        i=self.new()
        path=self.home/'history.jsonl'
        initial=json.dumps(dict(session_id=i,text="old"))+chr(10)
        path.write_text(initial)
        args=['clean','--id',i]
        key=self.invoke(*args)['apply_token']
        path.write_text(initial.replace("old","new"))
        self.invoke(*args,'--apply',key,code=2)
        self.assertTrue(self.exists(i))
        self.assertIn('new',path.read_text())

    def test_changed_history_during_native_command_is_retained(self):
        i=self.new()
        path=self.home/'history.jsonl'
        (self.home/'update-history').touch()
        path.write_text(json.dumps(dict(session_id=i,text='old'))+chr(10))
        image=self.scope(i)
        self.apply('clean','--id',i,'--scope','full',code=3)
        self.assertIn('new',path.read_text())
        self.assertTrue(image.exists())

    def test_linked_outputs_prevents_work_loss(self):
        d=self.workspace()
        (d/'outputs').rename(d/'work/out')
        (d/'outputs').symlink_to(d/'work/out')
        i=self.new(cwd=d)
        self.apply('clean','--id',i,'--scope','work')
        self.assertTrue((d/'outputs/example.txt').exists())

    def test_foreign_home_leaves_documents_untouched(self):
        d=self.workspace()
        i=self.new(cwd=d)
        dest=self.base/'other-profile'
        self.home.rename(dest)
        self.home=dest
        self.db=dest/'state_5.sqlite'
        self.env['CODEX_HOME']=str(dest)
        self.sql("UPDATE threads SET rollout_path=? WHERE id=?",str(next((dest/'archived_sessions').iterdir())),i)
        self.apply('clean','--id',i,'--scope','task')
        self.assertTrue((d/'outputs/example.txt').exists())

if __name__ == '__main__':
    unittest.main()
