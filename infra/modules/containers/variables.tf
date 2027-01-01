variable "project_id" {
  type = string
}

variable "database_url" {
  type      = string
  sensitive = true
}

variable "image_tag" {
  type    = string
  default = "latest"
}

variable "private_network_id" {
  description = "Réseau privé qui donne accès à la base de données"
  type        = string
}
