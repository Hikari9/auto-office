def test_dispatch_cache_cleanup_keeps_other_review(tmp_path, monkeypatch):
    from office import pycache_cleanup
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    cache = tmp_path / 'runs' / 'run' / 'pycache'
    for name in ('D1', 'D2'):
        (cache / name).mkdir(parents=True)
        (cache / name / 'x.pyc').write_bytes(b'abc')
    assert pycache_cleanup.cleanup('run', 'D1') == (1, 3, None)
    assert not (cache / 'D1').exists()
    assert (cache / 'D2' / 'x.pyc').exists()


def test_symlink_cache_is_left_alone(tmp_path, monkeypatch):
    from office import pycache_cleanup
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    run = tmp_path / 'runs' / 'run'
    run.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'x').write_text('keep')
    (run / 'pycache').symlink_to(outside, target_is_directory=True)
    assert pycache_cleanup.cleanup('run')[2] is not None
    assert (outside / 'x').read_text() == 'keep'


def test_process_liveness_defers_cleanup(tmp_path, monkeypatch):
    from office import dispatch
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    run = {'id': 'run'}
    d = {'id': 'D1', 'pid': 12, 'launcher': 'process'}
    pgid = tmp_path / 'runs' / 'run' / 'dispatches' / 'D1' / 'agent.pgid'
    pgid.parent.mkdir(parents=True)
    pgid.write_text('13')
    monkeypatch.setattr(dispatch, 'pid_gone', lambda pid: pid == 12)
    assert not dispatch._review_process_gone(run, d)
    monkeypatch.setattr(dispatch, 'pid_gone', lambda pid: True)
    monkeypatch.setattr(dispatch.portable, 'IS_WINDOWS', False)
    monkeypatch.setattr(dispatch, '_review_group_gone', lambda pid: False)
    assert not dispatch._review_process_gone(run, d)  # leader gone, descendant remains
    monkeypatch.setattr(dispatch, '_review_group_gone', lambda pid: True)
    assert dispatch._review_process_gone(run, d)
    monkeypatch.setattr(dispatch.portable, 'IS_WINDOWS', True)
    assert not dispatch._review_process_gone(run, d)  # unknown Windows job membership
    monkeypatch.setattr(dispatch.portable, 'IS_WINDOWS', False)
    pgid.unlink()
    assert not dispatch._review_process_gone(run, d)


def test_cache_removed_by_another_sweep_is_not_an_error(tmp_path, monkeypatch):
    import shutil
    from office import pycache_cleanup
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    cache = tmp_path / 'runs' / 'run' / 'pycache'
    (cache / 'D1').mkdir(parents=True)
    (cache / 'D1' / 'x.pyc').write_bytes(b'abc')
    real = shutil.rmtree

    def another_sweep_first(path, *args, **kwargs):
        real(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, 'rmtree', another_sweep_first)
    assert pycache_cleanup.cleanup('run') == (0, 0, None)
    assert not cache.exists()


def test_removal_stopped_by_a_file_another_sweep_removed_is_retried(tmp_path, monkeypatch):
    import shutil
    from office import pycache_cleanup
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    cache = tmp_path / 'runs' / 'run' / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'x.pyc').write_bytes(b'abc')
    (cache / 'y.pyc').write_bytes(b'abcd')
    real, calls = shutil.rmtree, []

    def stopped_once(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:  # a file this sweep listed is gone by the time it is deleted; the folder is still there
            raise FileNotFoundError(path)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, 'rmtree', stopped_once)
    assert pycache_cleanup.cleanup('run') == (1, 7, None)
    assert len(calls) == 2 and not cache.exists()


def test_folder_gone_on_the_last_removal_try_is_not_an_error(tmp_path, monkeypatch):
    import shutil
    from office import pycache_cleanup
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    cache = tmp_path / 'runs' / 'run' / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'x.pyc').write_bytes(b'abc')
    real, calls = shutil.rmtree, []

    def stopped_until_gone(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 3:  # the last try: another sweep removes the folder, then this removal stops on it
            real(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(shutil, 'rmtree', stopped_until_gone)
    assert pycache_cleanup.cleanup('run') == (0, 0, None)
    assert len(calls) == 3


def test_cache_removed_after_the_check_is_not_an_error(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path
    from office import pycache_cleanup
    monkeypatch.setenv('OFFICE_STATE_HOME', str(tmp_path))
    cache = tmp_path / 'runs' / 'run' / 'pycache'
    cache.mkdir(parents=True)
    (cache / 'x.pyc').write_bytes(b'abc')
    real_is_dir = Path.is_dir

    def another_sweep_first(self, *args, **kwargs):
        if self.name == 'pycache':  # another sweep removes the folder between the check and this one
            shutil.rmtree(self)
            return False
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'is_dir', another_sweep_first)
    assert pycache_cleanup.cleanup('run') == (0, 0, None)
    assert not cache.exists()
