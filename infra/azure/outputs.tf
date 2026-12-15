output "public_ip_address" {
  value = azurerm_public_ip.main.ip_address
}

# This is BACKEND_BASE_URL in .env.prod and the domain Caddyfile needs --
# see deployment-plan.md section 4/build order.
output "fqdn" {
  value = azurerm_public_ip.main.fqdn
}

output "ssh_command" {
  value = "ssh ${var.admin_username}@${azurerm_public_ip.main.fqdn}"
}
