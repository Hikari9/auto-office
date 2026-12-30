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
