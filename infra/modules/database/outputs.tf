output "host" {
  value     = try(scaleway_rdb_instance.main.load_balancer[0].ip, null)
  sensitive = true
}

output "port" {
  value = try(scaleway_rdb_instance.main.load_balancer[0].port, null)
}

output "name" {
  value = var.db_name
}

output "user" {
  value = var.db_user
}

output "password" {
  value     = var.db_password
  sensitive = true
}

# Accès public, réservé à GitHub Actions (migrations, imports manuels)
output "connection_url" {
  value = try(
    format(
      "postgresql+asyncpg://%s:%s@%s:%s/%s",
      var.db_user,
      replace(replace(replace(var.db_password, "@", "%40"), "#", "%23"), ":", "%3A"),
      scaleway_rdb_instance.main.load_balancer[0].ip,
      scaleway_rdb_instance.main.load_balancer[0].port,
      var.db_name
    ),
    null
  )
  sensitive = true
}

# Accès par le réseau privé, pour l'API et les fonctions. Sans try() : mieux vaut un
# déploiement en échec qu'une API sans base de données.
output "private_connection_url" {
  value = format(
    "postgresql+asyncpg://%s:%s@%s:%s/%s",
    var.db_user,
    replace(replace(replace(var.db_password, "@", "%40"), "#", "%23"), ":", "%3A"),
    scaleway_rdb_instance.main.private_network[0].ip,
    scaleway_rdb_instance.main.private_network[0].port,
    var.db_name
  )
  sensitive = true
}
