output "role_assignments" {
  description = "Role @ scope per VM (for the plan review)."
  value = merge(
    { for k, a in azurerm_role_assignment.database : k => "${a.role_definition_name} @ ${a.scope}" },
    { for k, a in azurerm_role_assignment.leader : k => "${a.role_definition_name} @ ${a.scope}" },
  )
}

output "worker_role_assignment_count" {
  value = length(azurerm_role_assignment.worker)
}
