terraform {
  required_providers {
    scaleway = {
      source  = "scaleway/scaleway"
      version = "~> 2.46"
    }
  }
}

# Réseau privé entre la base de données et ce qui s'y connecte (API, fonctions)
resource "scaleway_vpc_private_network" "main" {
  name       = "an577"
  project_id = var.project_id
  region     = "fr-par"
  tags       = ["an577"]
}
