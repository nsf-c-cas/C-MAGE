import hashlib
import json
from types import SimpleNamespace
import pytest
from cmage_mcp import science, pipeline


@pytest.mark.parametrize('smiles,confidence,classification', [
    ('CCO', 0.8431, 'high'), ('CCO', 0.8430, 'low'), ('<invalid>', 0.99, 'invalid')])
def test_raw_prediction_confidence_and_provenance(tmp_path, monkeypatch, smiles, confidence, classification):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'work').mkdir()
    (tmp_path / 'work/segments.json').write_text(json.dumps([dict(path='crop.png', segment_id='s000001', figure_id='f000001')]))
    calls = []
    class Model:
        def predict_image_file(self, path, **kwargs):
            calls.append((path, kwargs))
            return dict(smiles=smiles, confidence=confidence)
    monkeypatch.setattr(science, 'checked_models', lambda _: {})
    monkeypatch.setattr(science, 'load', lambda *args: Model())
    science.run('cxmolscribe', tmp_path, tmp_path)
    row = json.loads((tmp_path / 'work/predictions.json').read_text())[0]
    assert row['CXSMILES'] == smiles
    assert row['confidence'] == confidence
    assert row['confidence_class'] == classification
    assert row['provenance']['page'] is None and row['provenance']['bounding_box'] is None
    assert calls == [('crop.png', {'return_confidence': True})]


@pytest.mark.parametrize('confidence', [None, float('nan'), float('inf')])
def test_incomplete_predictions_fail(tmp_path, monkeypatch, confidence):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'work').mkdir()
    (tmp_path / 'work/segments.json').write_text(json.dumps([dict(path='crop.png', segment_id='s1', figure_id=None)]))
    model = SimpleNamespace(predict_image_file=lambda *a, **k: dict(smiles='CCO', confidence=confidence))
    monkeypatch.setattr(science, 'checked_models', lambda _: {})
    monkeypatch.setattr(science, 'load', lambda *args: model)
    with pytest.raises(ValueError, match='INCOMPLETE_PREDICTION'):
        science.run('cxmolscribe', tmp_path, tmp_path)
    assert not (tmp_path / 'work/predictions.json').exists()


@pytest.mark.parametrize('kind,empty,expected', [
    ('pdf', False, ['visualheist', 'decimer', 'cxmolscribe']),
    ('figure', False, ['decimer', 'cxmolscribe']), ('molecule', False, ['cxmolscribe']),
    ('pdf', True, ['visualheist']), ('figure', True, ['decimer'])])
def test_shared_pipeline_modes_and_empty_shortcut(tmp_path, monkeypatch, kind, empty, expected):
    for name in ('input', 'work', 'logs'):
        (tmp_path / name).mkdir()
    path = tmp_path / 'input/source.png'
    path.write_bytes(b'input')
    record = dict(input_file='input/source.png', sha256=hashlib.sha256(b'input').hexdigest(), input_kind=kind)
    cfg = SimpleNamespace(source=tmp_path, models=tmp_path, job_budget=1024**2)
    monkeypatch.setattr(pipeline, 'checked_models', lambda _: dict(source_commit='test'))
    stages, packaging = [], []
    engine = pipeline.Pipeline(cfg)
    def stage(name, directory, context):
        stages.append(name)
        value = [] if empty else [{'path': 'a.png', 'figure_id': 'f1'}]
        if name in ('visualheist', 'decimer'):
            (directory / 'work' / ('figures.json' if name == 'visualheist' else 'segments.json')).write_text(json.dumps(value))
    engine.stage = stage
    context = SimpleNamespace(check=lambda: None, report=lambda _: None, run=lambda *args: packaging.append(args))
    engine.extract(record, tmp_path, context)
    assert stages == expected
    assert len(packaging) == 1 and 'cmage_mcp.package' in packaging[0][0]
    if empty:
        assert json.loads((tmp_path / 'work/predictions.json').read_text()) == []


def test_bad_model_hash_fails_before_loader(tmp_path, monkeypatch):
    path = tmp_path / 'model.bin'
    path.write_bytes(b'incorrect model data')
    (tmp_path / 'manifest.json').write_text(json.dumps(dict(schema_version=1, files={'model.bin': '0' * 64})))
    def forbidden(*args):
        raise AssertionError('Loader must not run with an unverified model')
    monkeypatch.setattr(science, 'load', forbidden)
    with pytest.raises(ValueError, match='MODEL_HASH'):
        science.run('cxmolscribe', tmp_path, tmp_path, prepare=True)
