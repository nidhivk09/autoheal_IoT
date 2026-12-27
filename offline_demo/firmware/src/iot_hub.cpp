#include "iot_hub.h"

#include <ESPmDNS.h>
#include <PubSubClient.h>
#include <WiFi.h>
#include <sys/time.h>
#include <time.h>

#include <string>
#include <vector>


namespace {

struct MethodEntry {
    const char* name;
    hub::MethodHandler handler;
};

struct Inbound {
    std::string topic;
    std::string payload;
};

WiFiClient s_tls;  // OFFLINE DEMO: plain TCP to the laptop hub
PubSubClient s_mqtt(s_tls);
String s_hostName;
uint16_t s_port = 1884;  // offline hub port (1883 is often taken by a local mosquitto)
bool s_mdnsStarted = false;
Credentials s_creds;
uint32_t s_rid = 0;

MethodEntry s_methods[16];
size_t s_methodCount = 0;
hub::DesiredHandler s_desiredHandler = nullptr;
hub::ConnectedHandler s_connectedHandler = nullptr;

// PubSubClient reuses its buffer for the next packet, so the callback only
// copies messages here; they're handled after mqtt.loop() returns.
std::vector<Inbound> s_inbox;

const char* const kMethodPrefix = "$iothub/methods/POST/";
const char* const kTwinResPrefix = "$iothub/twin/res/";
const char* const kDesiredPrefix = "$iothub/twin/PATCH/properties/desired/";

// OFFLINE DEMO: the laptop hub sends its clock in the twin (server_time), so
// timestamps work on a network with no internet (no NTP).
void maybeSetClock(JsonVariantConst serverTime) {
    if (!serverTime.is<double>() && !serverTime.is<long>()) {
        return;
    }
    const double t = serverTime.as<double>();
    if (t < 1700000000 || nowEpoch() > 0) {
        return;
    }
    struct timeval tv;
    tv.tv_sec = (time_t)t;
    tv.tv_usec = (suseconds_t)((t - (double)tv.tv_sec) * 1e6);
    settimeofday(&tv, nullptr);
    LOGI("clock set from hub: %.0f", t);
}

// host may be an IP, a name, or <laptop>.local (resolved over mDNS).
bool resolveHub(IPAddress& out) {
    if (out.fromString(s_hostName)) {
        return true;
    }
    if (s_hostName.endsWith(".local")) {
        if (!s_mdnsStarted) {
            s_mdnsStarted = MDNS.begin(s_creds.deviceId.c_str());
        }
        out = MDNS.queryHost(s_hostName.substring(0, s_hostName.length() - 6), 2000);
        return out != IPAddress(0, 0, 0, 0);
    }
    return WiFi.hostByName(s_hostName.c_str(), out) == 1;
}

void onMqttMessage(char* topic, byte* payload, unsigned int length) {
    s_inbox.push_back({std::string(topic), std::string((const char*)payload, length)});
}

void requestTwin() {
    String topic = "$iothub/twin/GET/?$rid=get" + String(++s_rid);
    s_mqtt.publish(topic.c_str(), "");
}

void handleMethod(const std::string& topic, const std::string& payload) {
    // $iothub/methods/POST/{method name}/?$rid={request id}
    const size_t prefixLen = strlen(kMethodPrefix);
    const size_t nameEnd = topic.find("/?$rid=", prefixLen);
    if (nameEnd == std::string::npos) {
        return;
    }
    const std::string name = topic.substr(prefixLen, nameEnd - prefixLen);
    const std::string rid = topic.substr(nameEnd + 7);

    JsonDocument request;
    if (!payload.empty()) {
        deserializeJson(request, payload);
    }
    JsonDocument response;
    JsonObject responseObj = response.to<JsonObject>();

    int status = 404;
    bool found = false;
    for (size_t i = 0; i < s_methodCount; i++) {
        if (name == s_methods[i].name) {
            found = true;
            status = s_methods[i].handler(request.as<JsonVariantConst>(), responseObj);
            break;
        }
    }
    if (!found) {
        responseObj["error"] = "unknown method";
    }
    LOGI("direct method %s -> %d", name.c_str(), status);

    String body;
    serializeJson(response, body);
    String resTopic = "$iothub/methods/res/" + String(status) + "/?$rid=" + rid.c_str();
    s_mqtt.publish(resTopic.c_str(), body.c_str());
}

void handleTwinResponse(const std::string& topic, const std::string& payload) {
    // $iothub/twin/res/{status}/?$rid={request id}[&$version=...]
    const int status = atoi(topic.c_str() + strlen(kTwinResPrefix));
    const size_t ridPos = topic.find("$rid=");
    if (ridPos == std::string::npos) {
        return;
    }
    const bool isGet = topic.compare(ridPos + 5, 3, "get") == 0;
    if (!isGet) {
        if (status >= 300) {
            LOGI("reported properties update failed: %d", status);
        }
        return;
    }
    if (status != 200) {
        LOGI("twin GET failed: %d", status);
        return;
    }
    JsonDocument doc;
    if (deserializeJson(doc, payload) == DeserializationError::Ok) {
        maybeSetClock(doc["desired"]["server_time"]);
        if (s_desiredHandler) {
            s_desiredHandler(doc["desired"].as<JsonObjectConst>());
        }
    }
}

void handleDesiredPatch(const std::string& payload) {
    JsonDocument doc;
    if (deserializeJson(doc, payload) == DeserializationError::Ok) {
        maybeSetClock(doc["server_time"]);
        if (s_desiredHandler) {
            s_desiredHandler(doc.as<JsonObjectConst>());
        }
    }
}

void processInbox() {
    std::vector<Inbound> pending;
    pending.swap(s_inbox);
    for (const Inbound& msg : pending) {
        if (msg.topic.rfind(kMethodPrefix, 0) == 0) {
            handleMethod(msg.topic, msg.payload);
        } else if (msg.topic.rfind(kTwinResPrefix, 0) == 0) {
            handleTwinResponse(msg.topic, msg.payload);
        } else if (msg.topic.rfind(kDesiredPrefix, 0) == 0) {
            handleDesiredPatch(msg.payload);
        }
    }
}

}  // namespace

namespace hub {

void begin(const Credentials& creds) {
    s_creds = creds;
    s_hostName = s_creds.host;
    const int colon = s_hostName.indexOf(':');
    if (colon > 0) {
        s_port = (uint16_t)s_hostName.substring(colon + 1).toInt();
        s_hostName = s_hostName.substring(0, colon);
    }
    s_mqtt.setBufferSize(MQTT_BUFFER_BYTES);
    s_mqtt.setKeepAlive(30);
    s_mqtt.setSocketTimeout(10);
    s_mqtt.setCallback(onMqttMessage);
}

bool connect() {
    IPAddress ip;
    if (!resolveHub(ip)) {
        LOGI("mqtt: could not resolve hub host %s", s_hostName.c_str());
        return false;
    }
    s_mqtt.setServer(ip, s_port);
    LOGI("mqtt: connecting to local hub %s (%s:%u) as %s", s_hostName.c_str(), ip.toString().c_str(),
         (unsigned)s_port, s_creds.deviceId.c_str());
    if (!s_mqtt.connect(s_creds.deviceId.c_str())) {
        LOGI("mqtt: connect failed, state=%d", s_mqtt.state());
        s_tls.stop();
        return false;
    }
    s_mqtt.subscribe("$iothub/methods/POST/#");
    s_mqtt.subscribe("$iothub/twin/res/#");
    s_mqtt.subscribe("$iothub/twin/PATCH/properties/desired/#");
    requestTwin();
    LOGI("mqtt: connected");
    if (s_connectedHandler) {
        s_connectedHandler();
    }
    return true;
}

void disconnect() {
    s_mqtt.disconnect();
    s_tls.stop();
}

bool connected() { return s_mqtt.connected(); }

void loop() {
    s_mqtt.loop();
    processInbox();
}

bool tokenNeedsRefresh() { return false; }  // OFFLINE DEMO: no SAS tokens

bool publish(MsgKind kind, const char* body, bool replay) {
    if (!s_mqtt.connected()) {
        return false;
    }
    // Message properties ride on the topic; IoT Hub exposes them to the
    // ingestion service as application properties.
    String topic = "devices/" + s_creds.deviceId + "/messages/events/$.ct=application%2Fjson&$.ce=utf-8";
    if (kind == MsgKind::Event) {
        topic += "&type=event";
    }
    if (replay) {
        topic += "&replay=1";
    }
    return s_mqtt.publish(topic.c_str(), body);
}

bool reportProperties(JsonDocument& patch) {
    if (!s_mqtt.connected()) {
        return false;
    }
    String body;
    serializeJson(patch, body);
    String topic = "$iothub/twin/PATCH/properties/reported/?$rid=rep" + String(++s_rid);
    return s_mqtt.publish(topic.c_str(), body.c_str());
}

void registerMethod(const char* name, MethodHandler handler) {
    if (s_methodCount < sizeof(s_methods) / sizeof(s_methods[0])) {
        s_methods[s_methodCount++] = {name, handler};
    }
}

void onDesired(DesiredHandler handler) { s_desiredHandler = handler; }
void onConnected(ConnectedHandler handler) { s_connectedHandler = handler; }

}  // namespace hub
