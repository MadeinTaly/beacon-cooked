"""Client for a local or remote Beacon transmitter."""
from aiohttp import ClientSession, ClientTimeout
from .const import GatewayError
from .local_api import get_local_api

TIMEOUT = ClientTimeout(total=45, sock_connect=5)


async def get_api(hass, data):
    if data.get('connection_type', 'remote') == 'local':
        return await get_local_api(hass, data['adapter'], data.get('storage'))
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    return BeaconAPI(async_get_clientsession(hass), data['gateway_url'], data['token'])


class BeaconAPI:
    def __init__(self, session: ClientSession, url: str, token: str):
        self.session = session
        self.url = url.rstrip('/')
        self.headers = {'Authorization': f'Bearer {token}'}

    async def _read(self, request):
        async with request as response:
            if response.status >= 400:
                try:
                    text = (await response.json(content_type=None))['error']
                except (ValueError, KeyError, TypeError):
                    text = f'HTTP {response.status}'
                raise GatewayError(str(text), response.status)
            data = await response.json(content_type=None)
        if not isinstance(data, dict):
            raise ValueError('Invalid gateway reply')
        return data

    async def info(self):
        data = await self._read(self.session.get(self.url + '/v1/info', headers=self.headers, timeout=TIMEOUT))
        if data.get('api_version') != 1 or not data.get('gateway_id') or not isinstance(data.get('lights'), list):
            raise ValueError('Unsupported gateway API')
        return data

    async def post(self, path, body):
        return await self._read(self.session.post(self.url + path, headers=self.headers,
                                                  json=body, timeout=TIMEOUT))

    async def command(self, light_id, body, pair=False):
        return await self.post(f"/v1/lights/{light_id}/{'pair' if pair else 'command'}", body)

    async def discover(self):
        return await self.post('/v1/discover', {'seconds': 8})

    async def enroll(self, body):
        return await self.post('/v1/enroll', body)

    async def confirm(self, light_id, confirmed, effect=None):
        body = {'confirmed': confirmed}
        if effect is not None:
            body['effect'] = effect
        return await self.post(f'/v1/lights/{light_id}/confirm', body)

    async def update(self, light_id, body):
        return await self.post(f'/v1/lights/{light_id}/update', body)

    async def remove(self, light_id):
        return await self.post(f'/v1/lights/{light_id}/remove', {})

    async def check(self, light_id):
        return await self.post(f'/v1/lights/{light_id}/check', {})
