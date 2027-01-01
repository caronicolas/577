terraform {
  required_version = ">= 1.9"
  required_providers {
    scaleway = {
      source = "scaleway/scaleway"
      # < 2.83.0 : la v2.83.0 change l'identité de scaleway_rdb_database/user/privilege
      # et ne sait plus lire le state existant ("failed to decode identity").
      # Voir scaleway/terraform-provider-scaleway#4211. Retirer quand corrigé.
      version = "~> 2.46, < 2.83.0"
    }
  }
  backend "s3" {
    # Scaleway Object Storage comme backend Terraform
    # Configurer via : terraform init -backend-config=backend.tfvars
    bucket                      = "an577-tfstate"
    key                         = "terraform.tfstate"
    region                      = "fr-par"
    endpoints                   = { s3 = "https://s3.fr-par.scw.cloud" }
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
  }
}

provider "scaleway" {
  access_key = var.scw_access_key
  secret_key = var.scw_secret_key
  project_id = var.scw_project_id
  region     = "fr-par"
  zone       = "fr-par-1"
}

module "network" {
  source     = "./modules/network"
  project_id = var.scw_project_id
}

module "database" {
  source             = "./modules/database"
  project_id         = var.scw_project_id
  db_name            = var.db_name
  db_user            = var.db_user
  db_password        = var.db_password
  private_network_id = module.network.private_network_id
}

module "containers" {
  source             = "./modules/containers"
  project_id         = var.scw_project_id
  database_url       = module.database.private_connection_url
  private_network_id = module.network.private_network_id
  image_tag          = var.api_image_tag
}

module "functions" {
  source                 = "./modules/functions"
  project_id             = var.scw_project_id
  database_url           = module.database.private_connection_url
  private_network_id     = module.network.private_network_id
  assemblee_api_base_url = var.assemblee_api_base_url
  gouv_api_base_url      = var.gouv_api_base_url
  bsky_identifier        = var.bsky_identifier
  bsky_app_password      = var.bsky_app_password

  # Hashes calculés dans la CI (sha256sum) et passés via TF_VAR_zip_hashes.
  # Utiliser filesha256() en HCL provoque une re-évaluation à "" pendant
  # le plan expansion de terraform apply -target, causant "inconsistent final plan".
  zip_hashes = var.zip_hashes
}

module "frontend" {
  source     = "./modules/frontend"
  project_id = var.scw_project_id
}
