pub(super) const PROFILE: super::Profile = super::Profile {
    fields: &["url", "auth_type", "token_env", "ca_cert_path"],
    python_auth: |_| None,
};
