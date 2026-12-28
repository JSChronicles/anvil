pub(super) const PROFILE: super::Profile = super::Profile {
    fields: &[
        "api_url",
        "api_version",
        "token_env",
        "app_id",
        "private_key_env",
        "private_key_path",
    ],
    python_auth: |options| {
        // App signing, netrc and gh credentials still use PyGithub.
        let implicit = options.get("token_env").is_none()
            && !["GITHUB_TOKEN", "GH_TOKEN"]
                .iter()
                .any(|key| std::env::var(key).is_ok_and(|s| !s.trim().is_empty()));
        (options.get("app_id").is_some() || implicit)
            .then_some("GitHub requires GITHUB_TOKEN, GH_TOKEN, token_env or Python authentication")
    },
};
