"""
Private Supabase Storage backend for Django.
Uploads media files using the backend-only SUPABASE_SERVICE_ROLE_KEY and serves
private files via short-lived signed URLs without exposing service-role credentials.
"""

import json
import mimetypes
import posixpath
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


def supabase_storage_configured():
    return bool(
        getattr(settings, 'SUPABASE_URL', '')
        and getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', '')
    )


@deconstructible
class SupabasePrivateStorage(Storage):
    """
    Django Storage backend backed by a private Supabase Storage bucket.
    Never exposes SUPABASE_SERVICE_ROLE_KEY to clients; generates short-lived
    signed URLs for authorized reads.
    """

    def __init__(self, bucket=None, signed_url_ttl=None):
        self.bucket = bucket or getattr(settings, 'SUPABASE_STORAGE_BUCKET', 'student-profiles')
        self.signed_url_ttl = int(
            signed_url_ttl or getattr(settings, 'SUPABASE_SIGNED_URL_TTL', 3600)
        )
        self._signed_cache = {}
        self._cache_lock = threading.Lock()

    @property
    def base_url(self):
        return getattr(settings, 'SUPABASE_URL', '').rstrip('/')

    @property
    def service_key(self):
        return getattr(settings, 'SUPABASE_SERVICE_ROLE_KEY', '')

    def _normalize_name(self, name):
        clean = str(name or '').replace('\\', '/').lstrip('/')
        if clean.startswith('media/'):
            clean = clean[6:]
        return posixpath.normpath(clean).lstrip('./')

    def _headers(self, content_type=None, upsert=False):
        headers = {
            'apikey': self.service_key,
            'Authorization': f'Bearer {self.service_key}',
        }
        if content_type:
            headers['Content-Type'] = content_type
        if upsert:
            headers['x-upsert'] = 'true'
        return headers

    def _encode_path(self, clean_name):
        return '/'.join(urllib.parse.quote(part, safe='') for part in clean_name.split('/') if part)

    def _invalidate_cache(self, clean_name):
        with self._cache_lock:
            self._signed_cache.pop(clean_name, None)

    def _save(self, name, content):
        clean_name = self._normalize_name(name)
        if not supabase_storage_configured():
            raise RuntimeError('Supabase Storage is not configured (missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY).')

        if hasattr(content, 'seek'):
            content.seek(0)
        data = content.read()
        if isinstance(data, str):
            data = data.encode('utf-8')

        content_type = getattr(content, 'content_type', None) or mimetypes.guess_type(clean_name)[0] or 'application/octet-stream'
        encoded_path = self._encode_path(clean_name)
        url = f"{self.base_url}/storage/v1/object/{self.bucket}/{encoded_path}"

        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(content_type=content_type, upsert=True),
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"Supabase Storage upload failed with status {resp.status}")

        self._invalidate_cache(clean_name)
        return clean_name

    def _open(self, name, mode='rb'):
        clean_name = self._normalize_name(name)
        if not supabase_storage_configured():
            raise FileNotFoundError(f"Cannot open '{clean_name}': Supabase Storage is not configured.")

        encoded_path = self._encode_path(clean_name)
        url = f"{self.base_url}/storage/v1/object/authenticated/{self.bucket}/{encoded_path}"
        req = urllib.request.Request(url, headers=self._headers(), method='GET')
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return ContentFile(resp.read(), name=clean_name)
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 404):
                raise FileNotFoundError(f"File '{clean_name}' not found in Supabase Storage.") from exc
            raise

    def exists(self, name):
        clean_name = self._normalize_name(name)
        if not clean_name or not supabase_storage_configured():
            return False
        encoded_path = self._encode_path(clean_name)
        url = f"{self.base_url}/storage/v1/object/info/authenticated/{self.bucket}/{encoded_path}"
        req = urllib.request.Request(url, headers=self._headers(), method='GET')
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status == 200
        except urllib.error.HTTPError:
            return False
        except Exception:
            return False

    def size(self, name):
        clean_name = self._normalize_name(name)
        if not supabase_storage_configured():
            return 0
        encoded_path = self._encode_path(clean_name)
        url = f"{self.base_url}/storage/v1/object/info/authenticated/{self.bucket}/{encoded_path}"
        req = urllib.request.Request(url, headers=self._headers(), method='GET')
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode('utf-8'))
                return int(payload.get('size') or payload.get('metadata', {}).get('size') or 0)
        except Exception:
            return 0

    def delete(self, name):
        clean_name = self._normalize_name(name)
        if not clean_name or not supabase_storage_configured():
            return
        encoded_path = self._encode_path(clean_name)
        url = f"{self.base_url}/storage/v1/object/{self.bucket}/{encoded_path}"
        req = urllib.request.Request(url, headers=self._headers(), method='DELETE')
        try:
            with urllib.request.urlopen(req, timeout=10):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 404):
                raise
        finally:
            self._invalidate_cache(clean_name)

    def url(self, name):
        clean_name = self._normalize_name(name)
        if not clean_name:
            return ''
        if not supabase_storage_configured():
            media_url = getattr(settings, 'MEDIA_URL', '/media/').rstrip('/')
            return f"{media_url}/{clean_name}"

        now = time.time()
        with self._cache_lock:
            cached = self._signed_cache.get(clean_name)
            if cached and cached[1] > now:
                return cached[0]

        encoded_path = self._encode_path(clean_name)
        sign_url = f"{self.base_url}/storage/v1/object/sign/{self.bucket}/{encoded_path}"
        body = json.dumps({'expiresIn': self.signed_url_ttl}).encode('utf-8')
        req = urllib.request.Request(
            sign_url,
            data=body,
            headers=self._headers(content_type='application/json'),
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                signed_rel = data.get('signedURL') or data.get('signedUrl') or ''
                if signed_rel:
                    if signed_rel.startswith('http://') or signed_rel.startswith('https://'):
                        full_url = signed_rel
                    elif signed_rel.startswith('/storage/v1'):
                        full_url = f"{self.base_url}{signed_rel}"
                    else:
                        full_url = f"{self.base_url}/storage/v1{signed_rel if signed_rel.startswith('/') else '/' + signed_rel}"
                    cache_until = now + max(30, self.signed_url_ttl // 2)
                    with self._cache_lock:
                        self._signed_cache[clean_name] = (full_url, cache_until)
                    return full_url
        except Exception as exc:
            print(f"[Supabase Storage] Signed URL error for '{clean_name}': {exc}")

        media_url = getattr(settings, 'MEDIA_URL', '/media/').rstrip('/')
        return f"{media_url}/{clean_name}"

    def ensure_private_bucket(self):
        """Ensures the private bucket exists on Supabase Storage (backend-only operation)."""
        if not supabase_storage_configured():
            return False
        list_url = f"{self.base_url}/storage/v1/bucket/{self.bucket}"
        try:
            req = urllib.request.Request(list_url, headers=self._headers(), method='GET')
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode('utf-8'))
                    if data.get('public') is True:
                        upd = urllib.request.Request(
                            list_url,
                            data=json.dumps({'public': False}).encode('utf-8'),
                            headers=self._headers(content_type='application/json'),
                            method='PUT',
                        )
                        urllib.request.urlopen(upd, timeout=8).close()
                    return True
        except urllib.error.HTTPError as exc:
            if exc.code not in (400, 404):
                raise

        create_url = f"{self.base_url}/storage/v1/bucket"
        payload = json.dumps({
            'id': self.bucket,
            'name': self.bucket,
            'public': False,
        }).encode('utf-8')
        req = urllib.request.Request(
            create_url,
            data=payload,
            headers=self._headers(content_type='application/json'),
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status in (200, 201)
