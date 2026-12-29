// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
use crate::telemetry::{Batch, attr};
use opentelemetry_proto::tonic::{
    collector::{logs::v1::*, metrics::v1::*, trace::v1::*},
    common::v1::InstrumentationScope,
    logs::v1::{ResourceLogs, ScopeLogs},
    metrics::v1::{ResourceMetrics, ScopeMetrics},
    resource::v1::Resource,
    trace::v1::{ResourceSpans, ScopeSpans},
};
use prost::Message;
use reqwest::{
    Url,
    blocking::Client,
    header::{HeaderMap, HeaderName, HeaderValue},
};
use std::{env, io::Read, thread, time::Duration};

pub type Error = Box<dyn std::error::Error + Send + Sync>;
#[derive(Clone, Copy, Debug)]
pub enum Signal {
    Logs,
    Metrics,
    Traces,
}
impl Signal {
    pub fn path(self) -> &'static str {
        match self {
            Self::Logs => "logs",
            Self::Metrics => "metrics",
            Self::Traces => "traces",
        }
    }
    fn rejected(self, bytes: &[u8]) -> Option<u64> {
        let rejected = match self {
            Self::Logs => ExportLogsServiceResponse::decode(bytes)
                .ok()?
                .partial_success
                .map(|s| s.rejected_log_records),
            Self::Traces => ExportTraceServiceResponse::decode(bytes)
                .ok()?
                .partial_success
                .map(|s| s.rejected_spans),
            Self::Metrics => ExportMetricsServiceResponse::decode(bytes)
                .ok()?
                .partial_success
                .map(|s| s.rejected_data_points),
        };
        rejected.unwrap_or(0).try_into().ok()
    }
}
pub struct Packet {
    pub signal: Signal,
    pub body: Vec<u8>,
    pub items: u64,
}
fn resource() -> Result<Resource, Error> {
    let mut attributes = vec![attr("service.name", "roskva-agent")];
    let instance = match env::var("ROSKVA_INSTANCE") {
        Ok(value) if !value.is_empty() => value,
        _ => {
            let mut bytes = [0u8; 16];
            getrandom::fill(&mut bytes)
                .map_err(|_| "could not generate agent instance identity")?;
            format!("{:032x}", u128::from_be_bytes(bytes))
        }
    };
    attributes.push(attr("service.instance.id", instance));
    for (env_key, attr_key) in [("ROSKVA_SCOPE", "ros2.scope"), ("ROSKVA_ROBOT", "robot.id")] {
        if let Ok(value) = env::var(env_key) {
            attributes.push(attr(attr_key, value));
        }
    }
    Ok(Resource {
        attributes,
        ..Default::default()
    })
}

pub struct Encoder {
    resource: Option<Resource>,
    scope: Option<InstrumentationScope>,
}
impl Encoder {
    pub fn new() -> Result<Self, Error> {
        Ok(Self {
            resource: Some(resource()?),
            scope: Some(InstrumentationScope {
                name: "roskva".into(),
                version: env!("CARGO_PKG_VERSION").into(),
                ..Default::default()
            }),
        })
    }
    pub fn resource_labels(&self) -> serde_json::Value {
        use opentelemetry_proto::tonic::common::v1::any_value::Value::StringValue;
        let mut labels = serde_json::Map::new();
        for attr in self.resource.iter().flat_map(|r| &r.attributes) {
            if let Some(StringValue(text)) = attr.value.as_ref().and_then(|v| v.value.as_ref()) {
                // These operator-assigned resource labels are already public on the wire.
                if text.len() <= 256 {
                    labels.insert(attr.key.clone(), serde_json::Value::String(text.clone()));
                }
            }
        }
        labels.into()
    }
    pub fn batch(&self, batch: Batch) -> Vec<Packet> {
        let mut out = Vec::new();
        if !batch.logs.is_empty() {
            let items = batch.logs.len() as u64;
            let group = ScopeLogs {
                scope: self.scope.clone(),
                log_records: batch.logs,
                ..Default::default()
            };
            let request = ExportLogsServiceRequest {
                resource_logs: vec![ResourceLogs {
                    resource: self.resource.clone(),
                    scope_logs: vec![group],
                    ..Default::default()
                }],
            };
            out.push(Packet {
                signal: Signal::Logs,
                body: request.encode_to_vec(),
                items,
            });
        }
        if !batch.spans.is_empty() {
            let items = batch.spans.len() as u64;
            let group = ScopeSpans {
                scope: self.scope.clone(),
                spans: batch.spans,
                ..Default::default()
            };
            let request = ExportTraceServiceRequest {
                resource_spans: vec![ResourceSpans {
                    resource: self.resource.clone(),
                    scope_spans: vec![group],
                    ..Default::default()
                }],
            };
            out.push(Packet {
                signal: Signal::Traces,
                body: request.encode_to_vec(),
                items,
            });
        }
        if let Some(metrics) = batch.metrics {
            use opentelemetry_proto::tonic::metrics::v1::metric::Data;
            let items = metrics
                .iter()
                .map(|m| match m.data.as_ref() {
                    Some(Data::Sum(s)) => s.data_points.len(),
                    Some(Data::Gauge(g)) => g.data_points.len(),
                    Some(Data::Histogram(h)) => h.data_points.len(),
                    _ => 0,
                })
                .sum::<usize>();
            let group = ScopeMetrics {
                scope: self.scope.clone(),
                metrics,
                ..Default::default()
            };
            let request = ExportMetricsServiceRequest {
                resource_metrics: vec![ResourceMetrics {
                    resource: self.resource.clone(),
                    scope_metrics: vec![group],
                    ..Default::default()
                }],
            };
            out.push(Packet {
                signal: Signal::Metrics,
                body: request.encode_to_vec(),
                items: items as u64,
            });
        }
        out
    }
}

#[derive(Clone)]
pub struct Exporter {
    client: Client,
    endpoints: [Url; 3],
}
impl Exporter {
    pub fn from_env() -> Result<Self, Error> {
        let base = env::var("OTEL_EXPORTER_OTLP_ENDPOINT")
            .unwrap_or_else(|_| "http://127.0.0.1:4318".into());
        let mut urls = Vec::new();
        for signal in [Signal::Logs, Signal::Metrics, Signal::Traces] {
            let key = format!(
                "OTEL_EXPORTER_OTLP_{}_ENDPOINT",
                signal.path().to_ascii_uppercase()
            );
            let specific = env::var(key).ok();
            let mut url = Url::parse(specific.as_deref().unwrap_or(&base))
                .map_err(|_| "invalid OTLP endpoint URL")?;
            if !matches!(url.scheme(), "http" | "https")
                || !url.username().is_empty()
                || url.password().is_some()
                || url.fragment().is_some()
            {
                return Err(
                    "OTLP endpoint must be HTTP(S) without embedded credentials or fragment".into(),
                );
            }
            if specific.is_none() {
                url.path_segments_mut()
                    .map_err(|_| "invalid OTLP base path")?
                    .pop_if_empty()
                    .extend(["v1", signal.path()]);
            }
            urls.push(url);
        }
        let mut headers = HeaderMap::new();
        for pair in env::var("OTEL_EXPORTER_OTLP_HEADERS")
            .unwrap_or_default()
            .split(',')
            .filter(|s| !s.is_empty())
        {
            let (k, v) = pair.split_once('=').ok_or("invalid OTLP header format")?;
            let name = HeaderName::from_bytes(k.trim().as_bytes())
                .map_err(|_| "invalid OTLP header name")?;
            let value = percent_encoding::percent_decode_str(v.trim()).collect::<Vec<_>>();
            let mut value =
                HeaderValue::from_bytes(&value).map_err(|_| "invalid OTLP header value")?;
            value.set_sensitive(true);
            headers.insert(name, value);
        }
        headers.insert(
            "content-type",
            HeaderValue::from_static("application/x-protobuf"),
        );
        let mut builder = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .default_headers(headers)
            .timeout(Duration::from_secs(2));
        if let Some(path) = env::var_os("OTEL_EXPORTER_OTLP_CERTIFICATE") {
            let cert = reqwest::Certificate::from_pem(&std::fs::read(path)?)?;
            builder = builder.add_root_certificate(cert);
        }
        Ok(Self {
            client: builder.build()?,
            endpoints: urls.try_into().unwrap(),
        })
    }
    pub fn transport_settings(&self) -> serde_json::Value {
        // Paths, queries, authorization headers and certificate paths may contain secrets.
        let mut origins = serde_json::Map::new();
        for signal in [Signal::Logs, Signal::Metrics, Signal::Traces] {
            origins.insert(
                signal.path().into(),
                self.endpoints[signal as usize]
                    .origin()
                    .ascii_serialization()
                    .into(),
            );
        }
        origins.into()
    }
    pub fn send(&self, packet: &Packet) -> Result<u64, &'static str> {
        let url = &self.endpoints[packet.signal as usize];
        for attempt in 0..3 {
            match self
                .client
                .post(url.clone())
                .body(packet.body.clone())
                .send()
            {
                Ok(response) if response.status().is_success() => {
                    let media_type = response
                        .headers()
                        .get("content-type")
                        .and_then(|v| v.to_str().ok())
                        .and_then(|v| v.split(';').next());
                    if response.status() != 200
                        || !media_type.is_some_and(|v| {
                            v.trim().eq_ignore_ascii_case("application/x-protobuf")
                        })
                    {
                        return Err("invalid_reply");
                    }
                    let mut bytes = Vec::new();
                    response
                        .take(65537)
                        .read_to_end(&mut bytes)
                        .map_err(|_| "unreadable_reply")?;
                    if bytes.len() > 65536 {
                        return Err("oversized_reply");
                    }
                    return packet
                        .signal
                        .rejected(&bytes)
                        .filter(|n| *n <= packet.items)
                        .ok_or("invalid_reply");
                }
                Ok(response)
                    if !matches!(response.status().as_u16(), 408 | 429 | 502 | 503 | 504) =>
                {
                    return Err("rejected");
                }
                _ => (),
            }
            if attempt < 2 {
                let mut jitter = [0u8];
                let _ = getrandom::fill(&mut jitter);
                thread::sleep(Duration::from_millis(
                    (100 << attempt) + u64::from(jitter[0]) / 4,
                ));
            }
        }
        Err("retry_exhausted")
    }
}
