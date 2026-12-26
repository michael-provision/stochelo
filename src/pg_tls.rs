use std::fmt;
use std::fs::File;
use std::io::BufReader;
use std::str::FromStr;
use std::sync::{Arc, Once};

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::WebPkiServerVerifier;
use rustls::crypto::{verify_tls12_signature, verify_tls13_signature, CryptoProvider};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use rustls::{CertificateError, ClientConfig, DigitallySignedStruct, RootCertStore, SignatureScheme};
use tokio_postgres::config::{Host, SslMode};
use tokio_postgres::{Config as AsyncPgConfig, NoTls};
use tokio_postgres_rustls::MakeRustlsConnect;

static CRYPTO_PROVIDER_INIT: Once = Once::new();

#[allow(deprecated)]
fn ring_crypto_provider() -> CryptoProvider {
    rustls::crypto::ring::default_provider()
}

pub fn ensure_rustls_crypto_provider() {
    CRYPTO_PROVIDER_INIT.call_once(|| {
        let _ = ring_crypto_provider().install_default();
    });
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PgSslMode {
    Disable,
    Allow,
    Prefer,
    Require,
    VerifyCa,
    VerifyFull,
}

impl PgSslMode {
    pub fn parse(raw: &str) -> Result<Self, PgTlsError> {
        match raw.trim().to_ascii_lowercase().as_str() {
            "disable" => Ok(Self::Disable),
            "allow" => Ok(Self::Allow),
            "prefer" => Ok(Self::Prefer),
            "require" => Ok(Self::Require),
            "verify-ca" => Ok(Self::VerifyCa),
            "verify-full" => Ok(Self::VerifyFull),
            other => Err(PgTlsError::InvalidSslMode(other.to_owned())),
        }
    }

    pub fn allows_plaintext_fallback(self) -> bool {
        matches!(self, Self::Disable | Self::Allow | Self::Prefer)
    }

    pub fn requires_tls(self) -> bool {
        matches!(self, Self::Require | Self::VerifyCa | Self::VerifyFull)
    }

    pub fn verifies_ca(self, has_root_cert: bool) -> bool {
        match self {
            Self::VerifyCa | Self::VerifyFull => true,
            Self::Require => has_root_cert,
            Self::Disable | Self::Allow | Self::Prefer => false,
        }
    }

    pub fn verifies_hostname(self) -> bool {
        matches!(self, Self::VerifyFull)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PgTlsOptions {
    pub sslmode: PgSslMode,
    pub sslrootcert: Option<String>,
    pub sslcert: Option<String>,
    pub sslkey: Option<String>,
}

impl Default for PgTlsOptions {
    fn default() -> Self {
        Self {
            sslmode: PgSslMode::Prefer,
            sslrootcert: None,
            sslcert: None,
            sslkey: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PgTlsError {
    InvalidSslMode(String),
    InvalidDsn(String),
    ClientCertPairIncomplete,
    Io(String),
    CertParse(String),
    ConfigBuild(String),
}

impl fmt::Display for PgTlsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidSslMode(v) => write!(f, "invalid sslmode value: \"{v}\""),
            Self::InvalidDsn(msg) => write!(f, "invalid PostgreSQL DSN: {msg}"),
            Self::ClientCertPairIncomplete => {
                write!(f, "sslcert and sslkey must both be specified together")
            }
            Self::Io(msg) => write!(f, "TLS file I/O error: {msg}"),
            Self::CertParse(msg) => write!(f, "TLS certificate or key parse error: {msg}"),
            Self::ConfigBuild(msg) => write!(f, "TLS configuration error: {msg}"),
        }
    }
}

impl std::error::Error for PgTlsError {}

#[derive(Debug)]
pub enum PgConnectError {
    Tls(PgTlsError),
    Pg(tokio_postgres::Error),
}

impl fmt::Display for PgConnectError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Tls(e) => write!(f, "{e}"),
            Self::Pg(e) => write!(f, "{e}"),
        }
    }
}

impl std::error::Error for PgConnectError {}

impl From<PgTlsError> for PgConnectError {
    fn from(value: PgTlsError) -> Self {
        Self::Tls(value)
    }
}

impl From<tokio_postgres::Error> for PgConnectError {
    fn from(value: tokio_postgres::Error) -> Self {
        Self::Pg(value)
    }
}

#[derive(Debug, Clone)]
pub struct PgConnectSpec {
    pub pg_config: AsyncPgConfig,
    pub tls: PgTlsOptions,
    pub all_unix_hosts: bool,
}

fn quote_kv_value(val: &str) -> String {
    let mut out = String::with_capacity(val.len() + 2);
    out.push('\'');
    for ch in val.chars() {
        if ch == '\\' || ch == '\'' {
            out.push('\\');
        }
        out.push(ch);
    }
    out.push('\'');
    out
}

fn parse_kv_pairs(dsn: &str) -> Result<Vec<(String, String)>, PgTlsError> {
    let bytes = dsn.as_bytes();
    let n = bytes.len();
    let mut i = 0;
    let mut out = Vec::new();
    while i < n {
        while i < n && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= n {
            break;
        }
        let key_start = i;
        while i < n && bytes[i] != b'=' && !bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let key = dsn[key_start..i].to_owned();
        while i < n && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= n || bytes[i] != b'=' {
            return Err(PgTlsError::InvalidDsn(format!(
                "missing '=' after option '{key}'"
            )));
        }
        i += 1;
        while i < n && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let val = if i < n && bytes[i] == b'\'' {
            i += 1;
            let mut s = String::new();
            let mut closed = false;
            while i < n {
                if bytes[i] == b'\\' {
                    i += 1;
                    if i >= n {
                        return Err(PgTlsError::InvalidDsn(
                            "unterminated escape sequence in quoted value".to_owned(),
                        ));
                    }
                    let ch = dsn[i..].chars().next().expect("non-empty");
                    s.push(ch);
                    i += ch.len_utf8();
                } else if bytes[i] == b'\'' {
                    i += 1;
                    closed = true;
                    break;
                } else {
                    let ch = dsn[i..].chars().next().expect("non-empty");
                    s.push(ch);
                    i += ch.len_utf8();
                }
            }
            if !closed {
                return Err(PgTlsError::InvalidDsn(format!(
                    "unterminated quoted value for option '{key}'"
                )));
            }
            s
        } else {
            let val_start = i;
            let mut s = String::new();
            while i < n && !bytes[i].is_ascii_whitespace() {
                if bytes[i] == b'\\' && i + 1 < n {
                    i += 1;
                }
                let ch = dsn[i..].chars().next().expect("non-empty");
                s.push(ch);
                i += ch.len_utf8();
            }
            if s.is_empty() && val_start == i {
                String::new()
            } else {
                s
            }
        };
        out.push((key, val));
    }
    Ok(out)
}

fn percent_decode(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2]))
        {
            out.push((hi << 4) | lo);
            i += 3;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

pub(crate) fn split_pool_dsn(dsn: &str) -> Result<(std::borrow::Cow<'_, str>, String), PgTlsError> {
    if !dsn.starts_with("stochelo_timezone=") {
        return Ok((dsn.into(), "UTC".to_owned()));
    }
    let mut pairs = parse_kv_pairs(dsn)?.into_iter();
    let (_, timezone) = pairs
        .next()
        .ok_or_else(|| PgTlsError::InvalidDsn("missing pool timezone".into()))?;
    let clean = pairs
        .map(|(key, value)| format!("{key}={}", quote_kv_value(&value)))
        .collect::<Vec<_>>()
        .join(" ");
    Ok((clean.into(), timezone))
}

fn is_pg_url(dsn: &str) -> bool {
    dsn.starts_with("postgres://") || dsn.starts_with("postgresql://")
}

fn strip_tls_and_translate_url(dsn: &str) -> Result<(String, PgTlsOptions), PgTlsError> {
    let mut tls = PgTlsOptions::default();
    let Some((base, query)) = dsn.split_once('?') else {
        return Ok((dsn.to_owned(), tls));
    };
    let mut kept: Vec<String> = Vec::new();
    for pair in query.split('&') {
        if pair.is_empty() {
            continue;
        }
        let (raw_k, raw_v) = match pair.split_once('=') {
            Some((k, v)) => (k, v),
            None => (pair, ""),
        };
        let key = percent_decode(raw_k);
        let val = percent_decode(raw_v);
        match key.as_str() {
            "sslmode" => {
                if !val.is_empty() {
                    tls.sslmode = PgSslMode::parse(&val)?;
                }
            }
            "sslrootcert" => {
                if !val.is_empty() {
                    tls.sslrootcert = Some(val);
                }
            }
            "sslcert" => {
                if !val.is_empty() {
                    tls.sslcert = Some(val);
                }
            }
            "sslkey" => {
                if !val.is_empty() {
                    tls.sslkey = Some(val);
                }
            }
            "keepalives_count" => {
                kept.push(format!("keepalives_retries={raw_v}"));
            }
            _ => kept.push(pair.to_owned()),
        }
    }
    let clean = if kept.is_empty() {
        base.to_owned()
    } else {
        format!("{base}?{}", kept.join("&"))
    };
    Ok((clean, tls))
}

fn strip_tls_and_translate_kv(dsn: &str) -> Result<(String, PgTlsOptions), PgTlsError> {
    let mut tls = PgTlsOptions::default();
    let pairs = parse_kv_pairs(dsn)?;
    let mut kept: Vec<String> = Vec::with_capacity(pairs.len());
    for (key, val) in pairs {
        match key.as_str() {
            "sslmode" => {
                if !val.is_empty() {
                    tls.sslmode = PgSslMode::parse(&val)?;
                }
            }
            "sslrootcert" => {
                if !val.is_empty() {
                    tls.sslrootcert = Some(val);
                }
            }
            "sslcert" => {
                if !val.is_empty() {
                    tls.sslcert = Some(val);
                }
            }
            "sslkey" => {
                if !val.is_empty() {
                    tls.sslkey = Some(val);
                }
            }
            "keepalives_count" => {
                kept.push(format!("keepalives_retries={}", quote_kv_value(&val)));
            }
            _ => {
                kept.push(format!("{key}={}", quote_kv_value(&val)));
            }
        }
    }
    Ok((kept.join(" "), tls))
}

fn is_all_unix_hosts(cfg: &AsyncPgConfig) -> bool {
    #[cfg(unix)]
    {
        !cfg.get_hosts().is_empty()
            && cfg.get_hostaddrs().is_empty()
            && cfg
                .get_hosts()
                .iter()
                .all(|h| matches!(h, Host::Unix(_)))
    }
    #[cfg(not(unix))]
    {
        let _ = cfg;
        false
    }
}

pub fn parse_pg_dsn(dsn: &str) -> Result<PgConnectSpec, PgTlsError> {
    let (clean_dsn, tls) = if is_pg_url(dsn) {
        strip_tls_and_translate_url(dsn)?
    } else {
        strip_tls_and_translate_kv(dsn)?
    };

    if tls.sslcert.is_some() != tls.sslkey.is_some() {
        return Err(PgTlsError::ClientCertPairIncomplete);
    }

    let mut pg_config = AsyncPgConfig::from_str(&clean_dsn)
        .map_err(|e| PgTlsError::InvalidDsn(e.to_string()))?;

    let all_unix_hosts = is_all_unix_hosts(&pg_config);
    let tp_ssl_mode = if all_unix_hosts {
        SslMode::Disable
    } else {
        match tls.sslmode {
            PgSslMode::Disable | PgSslMode::Allow => SslMode::Disable,
            PgSslMode::Prefer => SslMode::Prefer,
            PgSslMode::Require | PgSslMode::VerifyCa | PgSslMode::VerifyFull => SslMode::Require,
        }
    };
    pg_config.ssl_mode(tp_ssl_mode);

    Ok(PgConnectSpec {
        pg_config,
        tls,
        all_unix_hosts,
    })
}

#[derive(Debug)]
struct NoCertVerifyServerVerifier {
    provider: Arc<CryptoProvider>,
}

impl ServerCertVerifier for NoCertVerifyServerVerifier {
    fn verify_server_cert(
        &self,
        _end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}

#[derive(Debug)]
struct VerifyCaOnlyVerifier {
    inner: Arc<WebPkiServerVerifier>,
}

impl ServerCertVerifier for VerifyCaOnlyVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        match self
            .inner
            .verify_server_cert(end_entity, intermediates, server_name, ocsp_response, now)
        {
            Ok(verified) => Ok(verified),
            Err(rustls::Error::InvalidCertificate(
                CertificateError::NotValidForName | CertificateError::NotValidForNameContext { .. },
            )) => Ok(ServerCertVerified::assertion()),
            Err(other) => Err(other),
        }
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.inner.verify_tls12_signature(message, cert, dss)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        self.inner.verify_tls13_signature(message, cert, dss)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.inner.supported_verify_schemes()
    }
}

#[cfg(test)]
fn load_certs_from_pem_bytes(pem: &[u8]) -> Result<Vec<CertificateDer<'static>>, PgTlsError> {
    let mut reader = BufReader::new(pem);
    let certs: Vec<CertificateDer<'static>> = rustls_pemfile::certs(&mut reader)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| PgTlsError::CertParse(e.to_string()))?;
    if certs.is_empty() {
        return Err(PgTlsError::CertParse(
            "no PEM certificates found".to_owned(),
        ));
    }
    Ok(certs)
}

fn load_certs_from_file(path: &str) -> Result<Vec<CertificateDer<'static>>, PgTlsError> {
    let file = File::open(path).map_err(|e| PgTlsError::Io(format!("{path}: {e}")))?;
    let mut reader = BufReader::new(file);
    let certs: Vec<CertificateDer<'static>> = rustls_pemfile::certs(&mut reader)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| PgTlsError::CertParse(format!("{path}: {e}")))?;
    if certs.is_empty() {
        return Err(PgTlsError::CertParse(format!(
            "no PEM certificates found in {path}"
        )));
    }
    Ok(certs)
}

#[cfg(test)]
fn load_private_key_from_pem_bytes(pem: &[u8]) -> Result<PrivateKeyDer<'static>, PgTlsError> {
    let mut reader = BufReader::new(pem);
    rustls_pemfile::private_key(&mut reader)
        .map_err(|e| PgTlsError::CertParse(e.to_string()))?
        .ok_or_else(|| PgTlsError::CertParse("no PEM private key found".to_owned()))
}

fn load_private_key_from_file(path: &str) -> Result<PrivateKeyDer<'static>, PgTlsError> {
    let file = File::open(path).map_err(|e| PgTlsError::Io(format!("{path}: {e}")))?;
    let mut reader = BufReader::new(file);
    rustls_pemfile::private_key(&mut reader)
        .map_err(|e| PgTlsError::CertParse(format!("{path}: {e}")))?
        .ok_or_else(|| PgTlsError::CertParse(format!("no PEM private key found in {path}")))
}

fn build_root_cert_store(sslrootcert: Option<&str>) -> Result<RootCertStore, PgTlsError> {
    let mut store = RootCertStore::empty();
    match sslrootcert {
        Some(path) if !path.is_empty() && !path.eq_ignore_ascii_case("system") => {
            let certs = load_certs_from_file(path)?;
            let (added, _ignored) = store.add_parsable_certificates(certs);
            if added == 0 {
                return Err(PgTlsError::CertParse(format!(
                    "no valid root certificates in {path}"
                )));
            }
        }
        _ => {
            let native = rustls_native_certs::load_native_certs();
            if !native.certs.is_empty() {
                let _ = store.add_parsable_certificates(native.certs);
            }
            store.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        }
    }
    Ok(store)
}

fn build_server_verifier(
    tls: &PgTlsOptions,
    provider: Arc<CryptoProvider>,
    root_store_override: Option<RootCertStore>,
) -> Result<Arc<dyn ServerCertVerifier>, PgTlsError> {
    let has_root_cert = tls
        .sslrootcert
        .as_deref()
        .is_some_and(|p| !p.is_empty());

    if !tls.sslmode.verifies_ca(has_root_cert) {
        return Ok(Arc::new(NoCertVerifyServerVerifier { provider }));
    }

    let roots = match root_store_override {
        Some(store) => store,
        None => build_root_cert_store(tls.sslrootcert.as_deref())?,
    };
    let webpki = WebPkiServerVerifier::builder_with_provider(Arc::new(roots), provider)
        .build()
        .map_err(|e| PgTlsError::ConfigBuild(e.to_string()))?;

    if tls.sslmode.verifies_hostname() {
        Ok(webpki)
    } else {
        Ok(Arc::new(VerifyCaOnlyVerifier { inner: webpki }))
    }
}

pub fn build_rustls_client_config(tls: &PgTlsOptions) -> Result<ClientConfig, PgTlsError> {
    ensure_rustls_crypto_provider();
    let provider = Arc::new(ring_crypto_provider());
    let verifier = build_server_verifier(tls, Arc::clone(&provider), None)?;

    let builder = ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| PgTlsError::ConfigBuild(e.to_string()))?
        .dangerous()
        .with_custom_certificate_verifier(verifier);

    match (&tls.sslcert, &tls.sslkey) {
        (Some(cert_path), Some(key_path)) => {
            let certs = load_certs_from_file(cert_path)?;
            let key = load_private_key_from_file(key_path)?;
            builder
                .with_client_auth_cert(certs, key)
                .map_err(|e| PgTlsError::ConfigBuild(e.to_string()))
        }
        (None, None) => Ok(builder.with_no_client_auth()),
        _ => Err(PgTlsError::ClientCertPairIncomplete),
    }
}

pub async fn connect_tokio_postgres(
    dsn: &str,
) -> Result<(tokio_postgres::Client, tokio::task::JoinHandle<()>), PgConnectError> {
    connect_with_parameters(dsn, None).await
}

pub(crate) type PgParameters = Arc<std::collections::HashMap<String, String>>;
pub(crate) type PgParameterReader = Arc<dyn Fn() -> Option<PgParameters> + Send + Sync>;

fn spawn_connection<T>(
    connection: tokio_postgres::Connection<tokio_postgres::Socket, T>,
    parameters: Option<&mut PgParameterReader>,
) -> tokio::task::JoinHandle<()>
where
    T: tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin + Send + 'static,
{
    let Some(parameters) = parameters else {
        return tokio::spawn(async move {
            let _ = connection.await;
        });
    };
    let connection = Arc::new(std::sync::Mutex::new(connection));
    let reader = Arc::downgrade(&connection);
    *parameters = Arc::new(move || {
        let connection = reader.upgrade()?;
        Some(connection.lock().ok()?.parameter_snapshot())
    });
    tokio::spawn(std::future::poll_fn(move |cx| {
        let mut connection = connection.lock().expect("PostgreSQL connection lock");
        std::pin::Pin::new(&mut *connection).poll(cx).map(|_| ())
    }))
}

pub(crate) async fn connect_with_parameters(
    dsn: &str,
    parameters: Option<&mut PgParameterReader>,
) -> Result<(tokio_postgres::Client, tokio::task::JoinHandle<()>), PgConnectError> {
    let spec = parse_pg_dsn(dsn)?;
    if spec.all_unix_hosts || spec.tls.sslmode == PgSslMode::Disable {
        let (client, connection) = spec.pg_config.connect(NoTls).await?;
        return Ok((client, spawn_connection(connection, parameters)));
    }

    if spec.tls.sslmode == PgSslMode::Allow {
        let mut plain_cfg = spec.pg_config.clone();
        plain_cfg.ssl_mode(SslMode::Disable);
        if let Ok((client, connection)) = plain_cfg.connect(NoTls).await {
            return Ok((client, spawn_connection(connection, parameters)));
        }
        let tls_cfg = build_rustls_client_config(&PgTlsOptions {
            sslmode: PgSslMode::Require,
            ..spec.tls.clone()
        })?;
        let mut tls_pg_cfg = spec.pg_config;
        tls_pg_cfg.ssl_mode(SslMode::Require);
        let (client, connection) = tls_pg_cfg.connect(MakeRustlsConnect::new(tls_cfg)).await?;
        return Ok((client, spawn_connection(connection, parameters)));
    }

    let tls_cfg = build_rustls_client_config(&spec.tls)?;
    let (client, connection) = spec
        .pg_config
        .connect(MakeRustlsConnect::new(tls_cfg))
        .await?;
    Ok((client, spawn_connection(connection, parameters)))
}

pub fn connect_sync_postgres(dsn: &str) -> Result<postgres::Client, PgConnectError> {
    let spec = parse_pg_dsn(dsn)?;
    if spec.all_unix_hosts || spec.tls.sslmode == PgSslMode::Disable {
        let cfg = postgres::Config::from(spec.pg_config);
        return Ok(cfg.connect(NoTls)?);
    }

    if spec.tls.sslmode == PgSslMode::Allow {
        let mut plain_async = spec.pg_config.clone();
        plain_async.ssl_mode(SslMode::Disable);
        if let Ok(client) = postgres::Config::from(plain_async).connect(NoTls) {
            return Ok(client);
        }
        let tls_cfg = build_rustls_client_config(&PgTlsOptions {
            sslmode: PgSslMode::Require,
            ..spec.tls.clone()
        })?;
        let mut tls_async = spec.pg_config;
        tls_async.ssl_mode(SslMode::Require);
        return Ok(postgres::Config::from(tls_async).connect(MakeRustlsConnect::new(tls_cfg))?);
    }

    let tls_cfg = build_rustls_client_config(&spec.tls)?;
    let cfg = postgres::Config::from(spec.pg_config);
    Ok(cfg.connect(MakeRustlsConnect::new(tls_cfg))?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    const TEST_CA_PEM: &[u8] = b"\
-----BEGIN CERTIFICATE-----
MIIBfTCCASKgAwIBAgIUJgRzQyLM4XZLGpGAVd8ukHS4BcwwCgYIKoZIzj0EAwIw
GzEZMBcGA1UEAwwQU3RvY2hlbG8gVGVzdCBDQTAgFw0yNjEyMjMwMTI1MTlaGA8y
MTI2MTEyOTAxMjUxOVowGzEZMBcGA1UEAwwQU3RvY2hlbG8gVGVzdCBDQTBZMBMG
ByqGSM49AgEGCCqGSM49AwEHA0IABA6+d96Cfln90zMulW5eyhBTEFRBG/gC4/mQ
1ZtIz82OJqc+pdxaon6Cgvaqnlm8PqYgYfUGdXG/E4DaKP50kPyjQjBAMB0GA1Ud
DgQWBBSftq7svTWhufcusV/zICk4Ro2+yDAPBgNVHRMBAf8EBTADAQH/MA4GA1Ud
DwEB/wQEAwIBBjAKBggqhkjOPQQDAgNJADBGAiEAqMNMlopTwIKK4tmF+utrLecf
rIjWl2Q7gtn1O65whlICIQD7Wsz5RDBsKjtyCnFUOL6T5ZaXMcFjV/+LvMiQdv7U
PQ==
-----END CERTIFICATE-----
";

    const TEST_SRV_PEM: &[u8] = b"\
-----BEGIN CERTIFICATE-----
MIIBgzCCASqgAwIBAgIUYOuGrRoF3Xu2ZmX5z/Bp1lYyTo4wCgYIKoZIzj0EAwIw
GzEZMBcGA1UEAwwQU3RvY2hlbG8gVGVzdCBDQTAgFw0yNjEyMjMwMTI1MTlaGA8y
MTI2MTEyOTAxMjUxOVowGjEYMBYGA1UEAwwPZGIuZXhhbXBsZS50ZXN0MFkwEwYH
KoZIzj0CAQYIKoZIzj0DAQcDQgAE8xRV3mgE1ods/21H91UzRTMy2v/dpCRz7YXv
15MfILkbeUMkN9wePZ0GD338nLSi+9CJP/w0STdsc3VMqTRtxqNLMEkwCQYDVR0T
BAIwADALBgNVHQ8EBAMCB4AwEwYDVR0lBAwwCgYIKwYBBQUHAwEwGgYDVR0RBBMw
EYIPZGIuZXhhbXBsZS50ZXN0MAoGCCqGSM49BAMCA0cAMEQCIEBxEJ+07fZraw2K
mH7eZtl3jS9hx3EpprshR6LMbjs4AiApYofBP235TJhiXT0+erkOzqwPPxyPfuc0
wz+UjJebPA==
-----END CERTIFICATE-----
";

    const TEST_SRV_KEY_PEM: &[u8] = b"\
-----BEGIN EC PRIVATE KEY-----
MHcCAQEEIFqgtyLj5I+IGExh8WPEkc/ugtWB6gSTD3aX0vwdhlZvoAoGCCqGSM49
AwEHoUQDQgAE8xRV3mgE1ods/21H91UzRTMy2v/dpCRz7YXv15MfILkbeUMkN9we
PZ0GD338nLSi+9CJP/w0STdsc3VMqTRtxg==
-----END EC PRIVATE KEY-----
";

    const TEST_UNTRUSTED_PEM: &[u8] = b"\
-----BEGIN CERTIFICATE-----
MIIBhjCCASygAwIBAgIUP6LLZ5Nwav27pzKiVJmnZ729fnUwCgYIKoZIzj0EAwIw
GjEYMBYGA1UEAwwPZGIuZXhhbXBsZS50ZXN0MCAXDTI2MTIyMzAxMjUxOVoYDzIx
MjYxMTI5MDEyNTE5WjAaMRgwFgYDVQQDDA9kYi5leGFtcGxlLnRlc3QwWTATBgcq
hkjOPQIBBggqhkjOPQMBBwNCAARFWUCvHRx5X+nFN4mB1cFlJfQnHch/VLFIDv5R
nEvnASPoB28Vx2heBDCLwkCQ7ro5m+b2ExZxL8etRoQ5xRcqo04wTDAdBgNVHQ4E
FgQUnRXQkysPUCcGWPNgrFK2aJEaUFwwDwYDVR0TAQH/BAUwAwEB/zAaBgNVHREE
EzARgg9kYi5leGFtcGxlLnRlc3QwCgYIKoZIzj0EAwIDSAAwRQIgfagTbwOgqLb1
ssgJY7ggbdzWJvzKK0ObrqRqMa0y7L0CIQDb0guspupLVZLdPI3wLsvZQ/j3OYJb
mU0+of8vhFP5pQ==
-----END CERTIFICATE-----
";

    fn fixed_test_time() -> UnixTime {
        // 2030-01-01T00:00:00Z, within 2026-12-23..2126-11-29 validity window
        UnixTime::since_unix_epoch(Duration::from_secs(1_893_456_000))
    }

    fn test_root_store() -> RootCertStore {
        let mut store = RootCertStore::empty();
        let ca = load_certs_from_pem_bytes(TEST_CA_PEM).unwrap();
        let (added, _) = store.add_parsable_certificates(ca);
        assert_eq!(added, 1);
        store
    }

    #[test]
    fn sslmode_parse_and_lattice_properties() {
        let cases = [
            ("disable", PgSslMode::Disable, true, false, false, false, false),
            ("allow", PgSslMode::Allow, true, false, false, false, false),
            ("prefer", PgSslMode::Prefer, true, false, false, false, false),
            ("require", PgSslMode::Require, false, true, false, true, false),
            ("verify-ca", PgSslMode::VerifyCa, false, true, true, true, false),
            ("verify-full", PgSslMode::VerifyFull, false, true, true, true, true),
        ];
        for (raw, expected, plain_fb, req_tls, v_ca_no_rc, v_ca_with_rc, v_host) in cases {
            let parsed = PgSslMode::parse(raw).unwrap();
            assert_eq!(parsed, expected);
            assert_eq!(parsed.allows_plaintext_fallback(), plain_fb);
            assert_eq!(parsed.requires_tls(), req_tls);
            assert_eq!(parsed.verifies_ca(false), v_ca_no_rc);
            assert_eq!(parsed.verifies_ca(true), v_ca_with_rc);
            assert_eq!(parsed.verifies_hostname(), v_host);
        }
        assert!(matches!(
            PgSslMode::parse("invalid-mode"),
            Err(PgTlsError::InvalidSslMode(_))
        ));
    }

    #[test]
    fn pool_timezone_keeps_connection_options_intact() {
        let dsn = r"host='/tmp' dbname='café' password='a\'b\\c' options='-c statement_timeout=15000'";
        let (unchanged, default_zone) = split_pool_dsn(dsn).unwrap();
        assert_eq!(default_zone, "UTC");
        assert_eq!(unchanged, dsn);

        let key = format!("stochelo_timezone='Asia/Kathmandu' {dsn}");
        let (clean, zone) = split_pool_dsn(&key).unwrap();
        assert_eq!(zone, "Asia/Kathmandu");
        assert_eq!(parse_kv_pairs(&clean).unwrap(), parse_kv_pairs(dsn).unwrap());
    }

    #[test]
    fn parse_dsn_handles_tls_options_keepalives_and_unix_sockets() {
        let spec = parse_pg_dsn(
            "host='db.example.test' port='5432' dbname='app' user='app' \
             sslmode='verify-full' sslrootcert='/etc/ca.pem' \
             connect_timeout='5' application_name='stochelo_app' \
             options='-c statement_timeout=15000' \
             keepalives='1' keepalives_idle='30' keepalives_interval='10' keepalives_count='3' \
             target_session_attrs='read-write'",
        )
        .unwrap();
        assert_eq!(spec.tls.sslmode, PgSslMode::VerifyFull);
        assert_eq!(spec.tls.sslrootcert.as_deref(), Some("/etc/ca.pem"));
        assert!(!spec.all_unix_hosts);
        assert_eq!(spec.pg_config.get_ssl_mode(), SslMode::Require);
        assert_eq!(
            spec.pg_config.get_application_name(),
            Some("stochelo_app")
        );
        assert_eq!(
            spec.pg_config.get_options(),
            Some("-c statement_timeout=15000")
        );
        assert_eq!(spec.pg_config.get_connect_timeout(), Some(&Duration::from_secs(5)));
        assert_eq!(spec.pg_config.get_keepalives_retries(), Some(3));

        // URL format with verify-ca and keepalives_count
        let url_spec = parse_pg_dsn(
            "postgresql://u:p@db.example.test:5432/mydb?sslmode=verify-ca&keepalives_count=4",
        )
        .unwrap();
        assert_eq!(url_spec.tls.sslmode, PgSslMode::VerifyCa);
        assert_eq!(url_spec.pg_config.get_ssl_mode(), SslMode::Require);
        assert_eq!(url_spec.pg_config.get_keepalives_retries(), Some(4));

        // Incomplete client cert/key rejected
        let bad_pair = parse_pg_dsn("host=localhost dbname=app sslcert=/tmp/c.pem");
        assert!(matches!(bad_pair, Err(PgTlsError::ClientCertPairIncomplete)));

        // Unix socket automatically disables TLS negotiation
        #[cfg(unix)]
        {
            let unix_spec = parse_pg_dsn("host='/tmp' port='5432' dbname='app' sslmode='prefer'").unwrap();
            assert!(unix_spec.all_unix_hosts);
            assert_eq!(unix_spec.pg_config.get_ssl_mode(), SslMode::Disable);
        }
    }

    #[test]
    fn rustls_verifiers_enforce_require_verify_ca_and_verify_full() {
        ensure_rustls_crypto_provider();
        let provider = Arc::new(ring_crypto_provider());
        let srv_cert = load_certs_from_pem_bytes(TEST_SRV_PEM).unwrap().remove(0);
        let untrusted_cert = load_certs_from_pem_bytes(TEST_UNTRUSTED_PEM).unwrap().remove(0);
        let matching_host = ServerName::try_from("db.example.test").unwrap();
        let wrong_host = ServerName::try_from("wrong.example.test").unwrap();
        let now = fixed_test_time();

        // 1. require without sslrootcert: accepts untrusted cert and any host
        let req_verifier = build_server_verifier(
            &PgTlsOptions {
                sslmode: PgSslMode::Require,
                ..PgTlsOptions::default()
            },
            Arc::clone(&provider),
            None,
        )
        .unwrap();
        assert!(req_verifier
            .verify_server_cert(&untrusted_cert, &[], &wrong_host, &[], now)
            .is_ok());

        // 2. verify-ca: accepts CA-signed cert for both matching and mismatched host, rejects untrusted CA
        let vca_verifier = build_server_verifier(
            &PgTlsOptions {
                sslmode: PgSslMode::VerifyCa,
                ..PgTlsOptions::default()
            },
            Arc::clone(&provider),
            Some(test_root_store()),
        )
        .unwrap();
        assert!(vca_verifier
            .verify_server_cert(&srv_cert, &[], &matching_host, &[], now)
            .is_ok());
        assert!(vca_verifier
            .verify_server_cert(&srv_cert, &[], &wrong_host, &[], now)
            .is_ok());
        assert!(vca_verifier
            .verify_server_cert(&untrusted_cert, &[], &matching_host, &[], now)
            .is_err());

        // 3. verify-full: accepts CA-signed cert ONLY for matching host; rejects wrong host AND untrusted CA
        let vfull_verifier = build_server_verifier(
            &PgTlsOptions {
                sslmode: PgSslMode::VerifyFull,
                ..PgTlsOptions::default()
            },
            Arc::clone(&provider),
            Some(test_root_store()),
        )
        .unwrap();
        assert!(vfull_verifier
            .verify_server_cert(&srv_cert, &[], &matching_host, &[], now)
            .is_ok());
        assert!(vfull_verifier
            .verify_server_cert(&srv_cert, &[], &wrong_host, &[], now)
            .is_err());
        assert!(vfull_verifier
            .verify_server_cert(&untrusted_cert, &[], &matching_host, &[], now)
            .is_err());
    }

    #[test]
    fn rustls_client_config_builds_with_ca_and_client_certs() {
        ensure_rustls_crypto_provider();
        let pid = std::process::id();
        let tmp = std::env::temp_dir().join(format!("stochelo_tls_unit_{pid}"));
        std::fs::create_dir_all(&tmp).unwrap();
        let ca_path = tmp.join("ca.pem");
        let cert_path = tmp.join("client.pem");
        let key_path = tmp.join("client.key");
        std::fs::write(&ca_path, TEST_CA_PEM).unwrap();
        std::fs::write(&cert_path, TEST_SRV_PEM).unwrap();
        std::fs::write(&key_path, TEST_SRV_KEY_PEM).unwrap();

        for mode in [
            PgSslMode::Prefer,
            PgSslMode::Require,
            PgSslMode::VerifyCa,
            PgSslMode::VerifyFull,
        ] {
            let cfg = build_rustls_client_config(&PgTlsOptions {
                sslmode: mode,
                sslrootcert: Some(ca_path.to_string_lossy().into_owned()),
                sslcert: Some(cert_path.to_string_lossy().into_owned()),
                sslkey: Some(key_path.to_string_lossy().into_owned()),
            });
            assert!(cfg.is_ok(), "failed to build TLS config for {mode:?}: {:?}", cfg.err());
        }

        // System/webpki roots build cleanly for verify-ca and verify-full
        for mode in [PgSslMode::VerifyCa, PgSslMode::VerifyFull] {
            let cfg = build_rustls_client_config(&PgTlsOptions {
                sslmode: mode,
                ..PgTlsOptions::default()
            });
            assert!(cfg.is_ok(), "failed to build default-root TLS config for {mode:?}");
        }

        // Key parsing helper works directly
        assert!(load_private_key_from_pem_bytes(TEST_SRV_KEY_PEM).is_ok());

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
