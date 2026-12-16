"""Upload sessions, PUT streaming, validation and CORS (plan §4.2, §12.1, §12.2, §14.4, §15.5)."""
import hashlib
import time
import pytest
from PIL import Image
from conftest import ORIGIN, jpeg, pdf, png, uploaded
from cmage_mcp.config import JobError
from cmage_mcp.hosted import maintenance
from cmage_mcp.hosted.settings import Settings


def put(client, created, data, **headers):
    return client.put('/uploads/' + created['input_id'], content=data,
                      headers={'Authorization': 'Bearer ' + created['upload_token'], 'Origin': ORIGIN} | headers)


def test_put_round_trip_and_idempotent_resend(service, client, store):
    data = png()
    created, response = uploaded(service, client, data)
    body = response.json()
    assert response.status_code == 200 and body['sha256'] == hashlib.sha256(data).hexdigest()
    assert body['media_type'] == 'image/png' and response.headers['access-control-allow-origin'] == ORIGIN
    assert store.load_upload(created['input_id'])['status'] == 'ready'
    again = put(client, created, data)
    assert again.status_code == 200 and again.json() == body
    conflict = put(client, created, png(size=(17, 16)))
    assert conflict.status_code == 409 and conflict.json()['error']['code'] == 'CONTENT_CONFLICT'


def test_token_id_and_path_rejections_create_nothing(service, client, store):
    created = service.create_upload('a.png', 10, 'image/png', service.ui_version)
    assert put(client, dict(created, upload_token='wrong'), b'x' * 10).status_code == 401
    before = sorted(p.name for p in (store.root / 'uploads').iterdir())
    for path in ('/uploads/short', '/uploads/' + 'A' * 43, '/uploads/%2e%2e'):
        response = client.put(path, content=b'x', headers={'Authorization': 'Bearer x'})
        assert response.status_code == 404
    assert client.get('/uploads/' + created['input_id']).status_code == 405  # no GET download path
    assert sorted(p.name for p in (store.root / 'uploads').iterdir()) == before


def test_size_mismatch_keeps_session_for_retry(service, client, store):
    data = png()
    created = service.create_upload('a.png', len(data), 'image/png', service.ui_version)
    short = put(client, created, data[:-3])
    assert short.status_code == 400 and short.json()['error'] == dict(
        code='SIZE_MISMATCH', message=short.json()['error']['message'], retryable=True)
    assert store.load_upload(created['input_id'])['status'] == 'receiving'
    assert not list(store.upload_dir(created['input_id']).glob('input*'))
    assert put(client, created, data).status_code == 200


@pytest.mark.parametrize('data,declared,code', [
    (png(), 'application/pdf', 'FORMAT_MISMATCH'),
    (b'%PDF-1.4 not really', 'application/pdf', 'INVALID_FILE'),
    (b'plain text, no magic', 'image/png', 'FORMAT_MISMATCH'),
    (pdf(pages=21), 'application/pdf', 'PAGE_LIMIT'),
    (pdf(width=14400, height=14400), 'application/pdf', 'PIXEL_LIMIT'),
], ids=['png-as-pdf', 'broken-pdf', 'no-magic', 'pages', 'pixels'])
def test_server_decides_format_from_bytes(service, client, store, data, declared, code):
    name = '<img src=x onerror=alert(1)>.pdf'
    created, response = uploaded(service, client, data, media=declared, name=name)
    assert response.status_code == 422 and response.json()['error']['code'] == code
    assert name not in response.text
    retry = put(client, created, data)
    assert retry.json()['error']['code'] == code  # a rejected session never re-validates new bytes


def test_pdf_total_pixel_limit_is_hosted_only(tmp_path, store):
    from cmage_mcp.hosted.inspect import inspect
    path = tmp_path / 'input.pdf'
    path.write_bytes(pdf(pages=6, width=1500, height=1500))  # 6 × ~17.4 MP: each page passes, total does not
    assert inspect(path, 'application/pdf', 100_000_000) == dict(ok=False, code='PIXEL_LIMIT')
    from cmage_mcp.validation import validate
    assert validate(path, 'pdf') == {'valid': True}  # local behaviour unchanged


@pytest.mark.parametrize('mode', ['P', 'LA', 'I;16', 'CMYK'])
def test_image_mode_errors_name_the_mode(service, client, mode):
    data = jpeg('CMYK') if mode == 'CMYK' else png(mode=mode)
    media = 'image/jpeg' if mode == 'CMYK' else 'image/png'
    _, response = uploaded(service, client, data, media=media, name='secret-name.png')
    error = response.json()['error']
    assert error['code'] == 'IMAGE_MODE' and error['mode'] == mode and 'secret-name' not in response.text


def test_jpeg_aliases_and_case(service, client):
    created, response = uploaded(service, client, jpeg(), media='image/jpg', name='PHOTO.JPG')
    assert response.status_code == 200 and response.json()['media_type'] == 'image/jpeg'


@pytest.mark.parametrize('args,field', [
    (dict(size_bytes=0), 'size_bytes'), (dict(size_bytes=True), 'size_bytes'), (dict(size_bytes='12'), 'size_bytes'),
    (dict(size_bytes=None), 'size_bytes'), (dict(filename=''), 'filename'), (dict(filename='a\nb'), 'filename'),
    (dict(media_type=7), 'media_type')])
def test_create_upload_strict_arguments(service, args, field):
    values = dict(filename='a.png', size_bytes=10, media_type='image/png', ui_version=service.ui_version) | args
    with pytest.raises(JobError) as error:
        service.create_upload(**values)
    assert error.value.code == 'INVALID_ARGUMENT' and error.value.field == field


def test_create_upload_limits_and_ui_version(service):
    with pytest.raises(JobError, match='FILE_TOO_LARGE'):
        service.create_upload('a.pdf', 25 * 1024**2 + 1, 'application/pdf', service.ui_version)
    with pytest.raises(JobError, match='UNSUPPORTED_MEDIA_TYPE'):
        service.create_upload('a.gif', 10, 'image/gif', service.ui_version)
    with pytest.raises(JobError, match='UNSUPPORTED_UI_VERSION'):
        service.create_upload('a.png', 10, 'image/png', 'old')


def test_created_sessions_are_reclaimed_so_new_users_can_upload(tmp_path, sender):
    from conftest import make_cfg
    from cmage_mcp.hosted.service import Service
    from cmage_mcp.hosted.store import Store
    store = Store(make_cfg(tmp_path, create_ttl=0.3, max_incomplete=2))
    service = Service(store, send=sender, ui_version='v')
    for _ in range(2):
        service.create_upload('a.png', 10, 'image/png', 'v')
    with pytest.raises(JobError) as busy:
        service.create_upload('a.png', 10, 'image/png', 'v')
    assert busy.value.code == 'ADMISSION_BUSY' and busy.value.retryable
    time.sleep(0.4)
    maintenance.tick(store)
    assert store.uploads() == []
    service.create_upload('a.png', 10, 'image/png', 'v')


def test_stalled_receiving_lease_is_reclaimed_only_after_writer_ends(tmp_path, store, service, client):
    created = service.create_upload('a.png', 10, 'image/png', service.ui_version)
    store.begin_put(created['input_id'], created['upload_token'])
    meta = store.load_upload(created['input_id'])
    meta['progress_at'] = '2000-01-01T00:00:00+00:00'
    store.save_upload(meta)
    with store.lock('receive', created['input_id']):  # a live writer
        maintenance.tick(store)
        assert store.load_upload(created['input_id'])['status'] == 'receiving'
    maintenance.tick(store)
    assert store.load_upload(created['input_id']) is None


def test_cors_policy(client, service):
    created = service.create_upload('a.png', 10, 'image/png', service.ui_version)
    path = '/uploads/' + created['input_id']
    ok = client.options(path, headers={'Origin': 'https://a.wild.test', 'Access-Control-Request-Method': 'PUT'})
    assert ok.status_code == 204 and ok.headers['access-control-allow-origin'] == 'https://a.wild.test'
    assert 'access-control-allow-credentials' not in ok.headers
    for origin in ('https://evil.test', 'http://a.wild.test', 'https://wild.test.evil.test', 'null'):
        denied = client.options(path, headers={'Origin': origin})
        assert denied.status_code == 403 and 'access-control-allow-origin' not in denied.headers
    # A missing or disallowed origin never skips the token check.
    assert client.put(path, content=b'x' * 10).status_code == 401


def test_invalid_public_base_url_stops_startup(tmp_path):
    jobs = tmp_path / 'j'
    jobs.mkdir()
    base = dict(jobs=jobs, public_hostname='cmage.example.org', deployment='production', ingress_prefix='')
    for url in ('http://cmage.example.org', 'https://cmage.example.org/', 'https://other.example.org',
                'https://cmage.example.org/cmage', 'https://u@cmage.example.org'):
        with pytest.raises(ValueError):
            Settings(base_url=url, **base)
    assert Settings(base_url='https://cmage.example.org', **base).origin == 'https://cmage.example.org'
    with pytest.raises(ValueError):
        Settings(jobs=jobs, base_url='http://localhost/other')  # local prefix mismatch
    with pytest.raises(ValueError):
        Settings(jobs=jobs, model_mode='resident')


def test_stored_metadata_is_not_world_readable(service, client, store, ready_input):
    meta_path = store.upload_dir(ready_input) / 'upload.json'
    assert meta_path.stat().st_mode & 0o077 == 0
    assert 'upload_token' not in meta_path.read_text()


def test_exif_crop_reencoding(tmp_path):
    from cmage_mcp.hosted.crops import clean_png
    exif = Image.Exif()
    exif[0x8825] = {2: (37.0, 46.0, 0.0)}  # GPS IFD
    source = tmp_path / 'upload.jpg'
    source.write_bytes(jpeg(exif=exif.tobytes()))
    assert Image.open(source).getexif()
    target = tmp_path / 'crop.png'
    clean_png(source, target)
    data = target.read_bytes()
    assert data.startswith(b'\x89PNG\r\n\x1a\n') and data != source.read_bytes()
    with Image.open(target) as image:
        assert not image.getexif() and 'exif' not in image.info
