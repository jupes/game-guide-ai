terraform {
  required_version = ">= 1.5.0"
  backend "local" {}

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }
}

provider "google" {
  project = "game-guide-ai-cloud"
  region  = "us-central1"
}

locals {
  domain = "realmtavern.com"
}

resource "google_compute_global_address" "apex" {
  name         = "realmtavern-ipv4"
  address_type = "EXTERNAL"
  ip_version   = "IPV4"
}

resource "google_compute_region_network_endpoint_group" "run" {
  name                  = "realmtavern-neg"
  region                = "us-central1"
  network_endpoint_type = "SERVERLESS"

  cloud_run {
    service = "game-guide-ai"
  }
}

resource "google_compute_backend_service" "iap" {
  name                  = "realmtavern-backend"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "HTTP"
  enable_cdn            = false

  backend {
    group = google_compute_region_network_endpoint_group.run.id
  }

  # Start with Google-managed OAuth. Operators can configure a custom client in IAP.
  iap {
    enabled = true
  }

  lifecycle {
    ignore_changes = [
      iap[0].oauth2_client_id,
      iap[0].oauth2_client_secret,
    ]
  }
}

resource "google_compute_managed_ssl_certificate" "apex" {
  name = "realmtavern-cert"

  managed {
    domains = [local.domain]
  }
}

resource "google_compute_url_map" "https" {
  name = "realmtavern-https-map"

  # Unmatched hosts can redirect only to the canonical root.
  default_url_redirect {
    host_redirect          = local.domain
    path_redirect          = "/"
    redirect_response_code = "SEE_OTHER"
    strip_query            = true
  }

  host_rule {
    hosts        = [local.domain]
    path_matcher = "apex"
  }

  path_matcher {
    name            = "apex"
    default_service = google_compute_backend_service.iap.id

    path_rule {
      paths = ["/internal", "/internal/*"]

      url_redirect {
        host_redirect          = local.domain
        path_redirect          = "/"
        redirect_response_code = "SEE_OTHER"
        strip_query            = true
      }
    }
  }
}

resource "google_compute_url_map" "http" {
  name = "realmtavern-http-map"

  default_url_redirect {
    host_redirect          = local.domain
    https_redirect         = true
    path_redirect          = "/"
    redirect_response_code = "SEE_OTHER"
    strip_query            = true
  }

  host_rule {
    hosts        = [local.domain]
    path_matcher = "apex"
  }

  path_matcher {
    name = "apex"

    # Preserve ordinary deep links when upgrading the canonical host to HTTPS.
    default_url_redirect {
      host_redirect          = local.domain
      https_redirect         = true
      redirect_response_code = "MOVED_PERMANENTLY_DEFAULT"
      strip_query            = false
    }

    path_rule {
      paths = ["/internal", "/internal/*"]

      url_redirect {
        host_redirect          = local.domain
        https_redirect         = true
        path_redirect          = "/"
        redirect_response_code = "SEE_OTHER"
        strip_query            = true
      }
    }
  }
}

resource "google_compute_ssl_policy" "apex" {
  name            = "realmtavern-tls"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
}

resource "google_compute_target_https_proxy" "https" {
  name             = "realmtavern-https-proxy"
  url_map          = google_compute_url_map.https.id
  ssl_certificates = [google_compute_managed_ssl_certificate.apex.id]
  ssl_policy       = google_compute_ssl_policy.apex.id
}

resource "google_compute_target_http_proxy" "http" {
  name    = "realmtavern-http-proxy"
  url_map = google_compute_url_map.http.id
}

resource "google_compute_global_forwarding_rule" "https" {
  name                  = "realmtavern-https"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.apex.address
  ip_protocol           = "TCP"
  port_range            = "443"
  target                = google_compute_target_https_proxy.https.id
}

resource "google_compute_global_forwarding_rule" "http" {
  name                  = "realmtavern-http"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.apex.address
  ip_protocol           = "TCP"
  port_range            = "80"
  target                = google_compute_target_http_proxy.http.id
}

output "dns_ipv4" {
  description = "Global IPv4 address for the realmtavern.com A record."
  value       = google_compute_global_address.apex.address
}

output "certificate_name" {
  description = "Compute Engine managed certificate name for checking provisioning status."
  value       = google_compute_managed_ssl_certificate.apex.name
}
