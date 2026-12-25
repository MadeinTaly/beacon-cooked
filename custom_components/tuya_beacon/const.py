from aiohttp import ClientError

DOMAIN = 'tuya_beacon'
CONF_GATEWAY_URL = 'gateway_url'
CONF_TOKEN = 'token'
FEATURES = ['color', 'brightness', 'white', 'color_temp']


class GatewayError(ClientError):
    """The gateway refused or failed; the text is its own explanation."""

    def __init__(self, text, status=None):
        super().__init__(text)
        self.status = status


def is_remote(lamp):
    """Old gateways only know virtual remotes and report another protocol name."""
    return lamp.get('protocol') not in ('p1_key', 'p2')
