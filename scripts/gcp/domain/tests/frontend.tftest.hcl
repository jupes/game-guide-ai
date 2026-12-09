mock_provider "google" {
  mock_resource "google_compute_ssl_policy" {
    override_during = plan
    defaults        = { id = "projects/game-guide-ai-cloud/global/sslPolicies/realmtavern-tls" }
  }
  mock_resource "google_compute_global_address" {
    override_during = plan
    defaults        = { address = "192.0.2.1" }
  }
}

run "private_apex_frontend" {
  command = plan

  assert {
    condition = (
      google_compute_ssl_policy.apex.min_tls_version == "TLS_1_2" &&
      google_compute_ssl_policy.apex.profile == "MODERN" &&
      google_compute_target_https_proxy.https.ssl_policy == google_compute_ssl_policy.apex.id
    )
    error_message = "The HTTPS listener must use the modern policy with a TLS 1.2 minimum."
  }

  assert {
    condition = (
      one(google_compute_backend_service.iap.iap).enabled &&
      !google_compute_backend_service.iap.enable_cdn &&
      google_compute_backend_service.iap.load_balancing_scheme == "EXTERNAL_MANAGED" &&
      one(google_compute_region_network_endpoint_group.run.cloud_run).service == "game-guide-ai"
    )
    error_message = "The private Cloud Run backend requires IAP and uncached traffic."
  }

  assert {
    condition = alltrue([
      for url_map in [google_compute_url_map.https, google_compute_url_map.http] : (
        toset(one(url_map.host_rule).hosts) == toset(["realmtavern.com"]) &&
        one(url_map.default_url_redirect).host_redirect == "realmtavern.com" &&
        toset(one(one(url_map.path_matcher).path_rule).paths) == toset(["/internal", "/internal/*"]) &&
        one(one(one(url_map.path_matcher).path_rule).url_redirect).redirect_response_code == "SEE_OTHER" &&
        one(one(one(url_map.path_matcher).path_rule).url_redirect).path_redirect == "/" &&
        one(one(one(url_map.path_matcher).path_rule).url_redirect).strip_query
      )
    ])
    error_message = "Only the apex routes to the app. Scheduler paths on either listener must redirect to the root and strip the query."
  }

  assert {
    condition = (
      google_compute_global_forwarding_rule.https.port_range == "443" &&
      google_compute_global_forwarding_rule.http.port_range == "80" &&
      google_compute_global_forwarding_rule.http.ip_address == output.dns_ipv4 &&
      google_compute_global_forwarding_rule.https.ip_address == "192.0.2.1" &&
      one(one(google_compute_url_map.http.path_matcher).default_url_redirect).https_redirect &&
      toset(one(google_compute_managed_ssl_certificate.apex.managed).domains) == toset(["realmtavern.com"])
    )
    error_message = "The two listeners must support HTTPS upgrading and a certificate for the apex."
  }
}
