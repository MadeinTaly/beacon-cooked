"""Optional MQTT transport using the same serialized radio command path."""
import json
import logging
import sys
import threading
from pathlib import Path
source = Path(__file__).resolve().parents[1] / 'custom_components' / 'tuya_beacon'
if source.is_dir():
    sys.path.insert(0, str(source))
from beacon.controller import COLORS

LOG = logging.getLogger('beacon_cooked.mqtt')


class MQTTBridge:
    def __init__(self, gateway, config):
        import paho.mqtt.client as mqtt
        self.gateway = gateway
        self.config = config
        self.prefix = config.get('prefix', 'beacon_cooked').rstrip('/')
        self.pending = {}  # Light ID -> merged command.
        self.ready = threading.Condition()
        self.removed = set()
        self.client = mqtt.Client(client_id='beacon-cooked-' + gateway.config['gateway_id'])
        self.client.enable_logger(LOG)
        if config.get('username'):
            self.client.username_pw_set(config['username'], config.get('password'))
        if config.get('tls'):
            self.client.tls_set()
        self.client.will_set(self.prefix + '/availability', 'offline', retain=True)
        self.client.on_connect = self.on_connect
        self.client.on_connect_fail = self.on_connect_fail
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

    def start(self):
        self.client.connect_async(self.config['host'], self.config.get('port', 1883), 60)
        self.client.loop_start()
        threading.Thread(target=self.worker, daemon=True, name='beacon-mqtt').start()

    def publish_state(self, lamp):
        state = self.gateway.saved.get(lamp['id'], {}).get('state', {})
        # Home Assistant needs the key even when the state is unknown.
        data = {'state_source': 'last_command', 'device_acknowledged': False,
                'state': {True: 'ON', False: 'OFF'}.get(state.get('on'))}
        if 'effect' in state:
            data['effect'] = state['effect']
        self.client.publish(f"{self.prefix}/{lamp['id']}/state", json.dumps(data), retain=True)

    def on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            LOG.error('MQTT connection refused: %s', rc)
            return
        LOG.info('MQTT connected to %s', self.config['host'])
        client.subscribe(self.prefix + '/+/set')
        client.publish(self.prefix + '/availability', 'online', retain=True)
        for light_id in list(self.removed):  # Removed while the broker was away.
            self.withdraw(light_id)
        for lamp in list(self.gateway.config['lights']):
            try:
                self.register_light(lamp)
            except Exception:  # An exception here would end the network thread.
                LOG.exception('Cannot publish light %s', lamp.get('id'))

    def on_connect_fail(self, client, userdata):
        # Called while the connection error is being handled.
        LOG.warning('MQTT broker %s unreachable, retrying: %s', self.config['host'], sys.exc_info()[1])

    def on_disconnect(self, client, userdata, rc, properties=None):
        LOG.warning('MQTT disconnected (%s), reconnecting', rc)

    def discovery_topic(self, light_id):
        return f"homeassistant/light/beacon_cooked/{self.gateway.config['gateway_id']}_{light_id}/config"

    def clear_discovery(self, light_id):
        self.client.publish(self.discovery_topic(light_id), '', retain=True)

    def withdraw(self, light_id):
        self.clear_discovery(light_id)
        if self.light(light_id) is None:  # Removed, not just unconfirmed.
            self.client.publish(f'{self.prefix}/{light_id}/state', '', retain=True)

    def unregister_light(self, lamp):
        self.removed.add(lamp['id'])
        self.withdraw(lamp['id'])

    def register_light(self, lamp):
        if lamp.get('association') == 'unverified':
            self.unregister_light(lamp)
            return
        self.removed.discard(lamp['id'])
        self.publish_state(lamp)
        if not self.config.get('discovery', False):
            self.clear_discovery(lamp['id'])
            return
        unique = 'beacon_cooked_' + self.gateway.config['gateway_id'] + '_' + lamp['id']
        data = {'name': None, 'unique_id': unique, 'schema': 'json', 'optimistic': True,
                'command_topic': f"{self.prefix}/{lamp['id']}/set",
                'state_topic': f"{self.prefix}/{lamp['id']}/state",
                'availability_topic': self.prefix + '/availability',
                'supported_color_modes': ['onoff'], 'transition': False, 'flash': False,
                'device': {'identifiers': [unique], 'name': lamp['name'],
                           'model': 'Tuya Beacon virtual remote group',
                           'manufacturer': 'Tuya compatible'}}
        if 'color' in lamp.get('features', ['color']):
            data.update(effect=True, effect_list=list(COLORS))
        self.client.publish(self.discovery_topic(lamp['id']), json.dumps(data), retain=True)

    def on_message(self, client, userdata, message):
        if message.retain:
            LOG.warning('Ignored retained command on %s', message.topic)
            return
        try:
            if len(message.payload) > 1024:
                raise ValueError('Payload over 1024 bytes')
            body = json.loads(message.payload)
            if not isinstance(body, dict) or not {'state', 'effect'} & set(body):
                raise ValueError('Expected state and/or effect')
            command = {}
            if 'state' in body:
                if body['state'] not in ('ON', 'OFF'):
                    raise ValueError('state must be ON or OFF')
                command['on'] = body['state'] == 'ON'
            if 'effect' in body:
                if body['effect'] not in list(COLORS):
                    raise ValueError('Unknown effect')
                command['effect'] = body['effect']
            light_id = message.topic.split('/')[-2]
            if self.light(light_id) is None:
                raise ValueError('Unknown light')
        except (ValueError, RecursionError) as error:
            LOG.warning('Ignored command on %s: %s', message.topic, error)
            return
        with self.ready:
            if command.get('on') is False:
                self.pending[light_id] = {'on': False}
            else:
                self.pending.setdefault(light_id, {}).update(command)
            self.ready.notify()

    def light(self, light_id):
        return next((x for x in self.gateway.config['lights'] if x['id'] == light_id), None)

    def next_command(self):
        with self.ready:
            self.ready.wait_for(lambda: self.pending)
            light_id = next(iter(self.pending))
            return light_id, self.pending.pop(light_id)

    def process(self, light_id, command):
        parts = [command]
        if command.get('on') is False and len(command) > 1:
            # An effect that arrived after OFF: the gateway drops it when sent in one body.
            parts = [{'on': False}, {key: value for key, value in command.items() if key != 'on'}]
        try:
            for part in parts:
                self.gateway.execute(light_id, part)
        except Exception as error:
            if isinstance(error, (KeyError, ValueError)):
                LOG.warning('Command for %s refused: %s', light_id, error)
            else:
                LOG.exception('MQTT transmission failed for %s', light_id)
            lamp = self.light(light_id)
            if lamp:  # Undo the optimistic state shown by Home Assistant.
                self.publish_state(lamp)

    def worker(self):
        while True:
            light_id, command = self.next_command()
            try:
                self.process(light_id, command)
            except Exception:
                LOG.exception('MQTT command failed for %s', light_id)
