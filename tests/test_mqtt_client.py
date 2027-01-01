"""Tests for Hafele MQTT client."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiomqtt.exceptions import MqttError

from custom_components.hafele_local_mqtt import mqtt_client as mqtt_client_module
from custom_components.hafele_local_mqtt.mqtt_client import HafeleMQTTClient


@pytest.mark.asyncio
async def test_mqtt_client_init_ha_mqtt(mock_hass):
    """Test MQTT client initialization with HA MQTT."""
    client = HafeleMQTTClient(mock_hass, "hafele")
    assert client._use_ha_mqtt is True
    assert client.topic_prefix == "hafele"


@pytest.mark.asyncio
async def test_mqtt_client_init_direct(mock_hass):
    """Test MQTT client initialization with direct connection."""
    client = HafeleMQTTClient(
        mock_hass, "hafele", broker="localhost", port=1883
    )
    assert client._use_ha_mqtt is False
    assert client._broker == "localhost"
    assert client._port == 1883


@pytest.mark.asyncio
@patch("custom_components.hafele_local_mqtt.mqtt_client.mqtt")
async def test_mqtt_client_connect_ha_mqtt(mock_mqtt, mock_hass):
    """Test connecting via HA MQTT."""
    mock_mqtt.is_connected.return_value = True
    
    client = HafeleMQTTClient(mock_hass, "hafele")
    await client.async_connect()
    
    # HA MQTT path doesn't set _connected (only direct connection does)
    assert not client._use_ha_mqtt or mock_mqtt.is_connected.called


@pytest.mark.asyncio
@patch("custom_components.hafele_local_mqtt.mqtt_client.mqtt")
async def test_mqtt_client_connect_ha_mqtt_not_connected(mock_mqtt, mock_hass):
    """Test connecting via HA MQTT when not connected."""
    mock_mqtt.is_connected.return_value = False
    
    client = HafeleMQTTClient(mock_hass, "hafele")
    
    with pytest.raises(ConnectionError):
        await client.async_connect()


@pytest.mark.asyncio
async def test_mqtt_client_publish_dict(mock_hass, mock_mqtt_client):
    """Test publishing dict payload."""
    with patch("custom_components.hafele_local_mqtt.mqtt_client.mqtt") as mock_mqtt:
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.async_publish = AsyncMock()
        
        client = HafeleMQTTClient(mock_hass, "hafele")
        await client.async_connect()
        
        payload = {"lightness": 0.5}
        await client.async_publish("test/topic", payload)
        
        # Verify JSON serialization (async_publish(hass, topic, payload, ...))
        call_args = mock_mqtt.async_publish.call_args
        assert call_args[0][2] == json.dumps(payload)


@pytest.mark.asyncio
async def test_mqtt_client_publish_bool(mock_hass, mock_mqtt_client):
    """Test publishing boolean payload."""
    with patch("custom_components.hafele_local_mqtt.mqtt_client.mqtt") as mock_mqtt:
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.async_publish = AsyncMock()
        
        client = HafeleMQTTClient(mock_hass, "hafele")
        await client.async_connect()
        
        await client.async_publish("test/topic", True)
        
        call_args = mock_mqtt.async_publish.call_args
        assert call_args[0][2] == "true"


@pytest.mark.asyncio
async def test_mqtt_client_subscribe(mock_hass):
    """Test subscribing to topic."""
    with patch("custom_components.hafele_local_mqtt.mqtt_client.mqtt") as mock_mqtt:
        mock_mqtt.is_connected.return_value = True
        mock_mqtt.async_subscribe = AsyncMock(return_value=MagicMock())
        
        client = HafeleMQTTClient(mock_hass, "hafele")
        await client.async_connect()
        
        callback = MagicMock()
        unsubscribe = await client.async_subscribe("test/topic", callback)
        
        assert unsubscribe is not None
        assert "test/topic" in client._subscriptions


class FakeAiomqttClient:
    """Stand-in for aiomqtt.Client whose message stream the test controls."""

    def __init__(self, connect_error=None):
        self.connect_error = connect_error
        self.queue: asyncio.Queue = asyncio.Queue()
        self.subscribe = AsyncMock()
        self.unsubscribe = AsyncMock()
        self.publish = AsyncMock()
        self.closed = False

    async def __aenter__(self):
        if self.connect_error:
            raise self.connect_error
        return self

    async def __aexit__(self, *args):
        self.closed = True

    @property
    def messages(self):
        return self._iterate()

    async def _iterate(self):
        while True:
            item = await self.queue.get()
            if isinstance(item, Exception):
                raise item
            yield item

    def drop_connection(self):
        self.queue.put_nowait(MqttError("Keep alive timeout"))


def fake_message(topic, payload):
    msg = MagicMock()
    msg.topic.value = topic
    msg.payload = json.dumps(payload).encode()
    return msg


async def wait_until(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


@pytest.fixture
def fake_clients(monkeypatch):
    """Queue of fake clients handed out on each (re)connect; reconnect delays disabled."""
    clients: list[FakeAiomqttClient] = []
    created: list[FakeAiomqttClient] = []

    def factory(**_kwargs):
        client = clients.pop(0)
        created.append(client)
        return client

    monkeypatch.setattr(mqtt_client_module, "MQTTClient", factory)
    monkeypatch.setattr(mqtt_client_module, "RECONNECT_MIN_DELAY", 0)
    monkeypatch.setattr(mqtt_client_module, "RECONNECT_MAX_DELAY", 0)
    return clients, created


@pytest.mark.asyncio
async def test_direct_reconnects_and_resubscribes_after_connection_loss(mock_hass, fake_clients):
    """A dropped direct connection is re-established and subscriptions restored."""
    pending, created = fake_clients
    first, second = FakeAiomqttClient(), FakeAiomqttClient()
    pending.extend([first, second])
    client = HafeleMQTTClient(mock_hass, "hafele", broker="broker", port=1883)
    await client.async_connect()
    callback = MagicMock()
    await client.async_subscribe("hafele/lamp/status", callback, qos=1)

    first.drop_connection()
    await wait_until(lambda: second.subscribe.await_count == 1)

    second.subscribe.assert_awaited_once_with("hafele/lamp/status", qos=1)
    assert first.closed
    assert client._connected
    second.queue.put_nowait(fake_message("hafele/lamp/status", {"lightness": 1}))
    await wait_until(lambda: callback.called)
    callback.assert_called_once_with("hafele/lamp/status", {"lightness": 1})
    await client.async_publish("hafele/lamp/get", {})
    second.publish.assert_awaited_once()
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_direct_retries_until_broker_is_back(mock_hass, fake_clients):
    """Failed reconnects are retried; meanwhile publishing fails fast."""
    pending, created = fake_clients
    first = FakeAiomqttClient()
    unreachable = FakeAiomqttClient(connect_error=MqttError("Connection refused"))
    recovered = FakeAiomqttClient()
    pending.extend([first, unreachable, recovered])
    client = HafeleMQTTClient(mock_hass, "hafele", broker="broker", port=1883)
    await client.async_connect()
    # Hold the loop after the failed attempt so the disconnected state is observable
    gate = asyncio.Event()
    real_sleep = asyncio.sleep

    async def gated_sleep(delay):
        if unreachable in created and recovered not in created:
            await gate.wait()
        await real_sleep(0)

    with patch.object(mqtt_client_module.asyncio, "sleep", gated_sleep):
        first.drop_connection()
        await wait_until(lambda: unreachable in created)
        assert not client._connected
        with pytest.raises(ConnectionError):
            await client.async_publish("hafele/lamp/get", {})
        gate.set()
        await wait_until(lambda: client._connected)

    assert client._mqtt_client is recovered
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_direct_disconnect_stops_connection_loop(mock_hass, fake_clients):
    """Disconnecting cancels the supervisor and closes the connection."""
    pending, _ = fake_clients
    only = FakeAiomqttClient()
    pending.append(only)
    client = HafeleMQTTClient(mock_hass, "hafele", broker="broker", port=1883)
    await client.async_connect()
    task = client._connection_task

    await client.async_disconnect()

    assert task.done()
    assert only.closed
    assert not client._connected
