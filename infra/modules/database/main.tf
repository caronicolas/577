terraform {
  required_providers {
    scaleway = {
      source  = "scaleway/scaleway"
      version = "~> 2.46"
    }
  }
}

resource "scaleway_rdb_instance" "main" {
  name           = "an577-db"
  node_type      = "DB-DEV-S"
  engine         = "PostgreSQL-16"
  is_ha_cluster  = false
  disable_backup = false
  user_name      = var.db_user
  password       = var.db_password
  project_id     = var.project_id
  region         = "fr-par"

  private_network {
    pn_id       = var.private_network_id
    enable_ipam = true
  }

  # Accès public, à garder déclaré : sans ce bloc, Scaleway pourrait retirer l'adresse
  # dont GitHub Actions a besoin pour les migrations
  load_balancer {}

  tags = ["an577", "production"]

  # Recréer l'instance effacerait toutes les données
  lifecycle {
    prevent_destroy = true
  }
}

resource "scaleway_rdb_database" "main" {
  instance_id = scaleway_rdb_instance.main.id
  name        = var.db_name
}

resource "scaleway_rdb_privilege" "main" {
  instance_id   = scaleway_rdb_instance.main.id
  user_name     = var.db_user
  database_name = var.db_name
  permission    = "all"
}
