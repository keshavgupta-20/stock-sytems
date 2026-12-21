# Stock Sectors batch environment: leader + database VMs, storage and Service Bus in the
# primary region (Central India); one OCR worker per extra region (South India, East Asia).
# terraform plan only until the owner approves an apply (see ../../README.md).

resource "azurerm_resource_group" "this" {
  name     = var.resource_group_name
  location = var.location
  tags     = local.tags
}

module "networking" {
  source                       = "../../modules/networking"
  name_prefix                  = local.name_prefix
  location                     = var.location
  resource_group_name          = azurerm_resource_group.this.name
  address_space                = var.address_space
  leader_subnet_cidr           = var.leader_subnet_cidr
  database_subnet_cidr         = var.database_subnet_cidr
  private_endpoint_subnet_cidr = var.private_endpoint_subnet_cidr
  bastion_subnet_cidr          = var.bastion_subnet_cidr
  leader_private_ip            = local.leader_private_ip
  database_private_ip          = local.database_private_ip
  database_api_port            = var.database_api_port
  enable_bastion               = var.enable_bastion
  bastion_sku                  = var.bastion_sku
  enable_nat_gateway           = var.enable_nat_gateway
  enable_private_endpoints     = var.enable_private_endpoints
  zones                        = var.zone == null ? [] : [var.zone]
  tags                         = local.tags
}

# one VNet per worker region, peered to the hub
module "spoke" {
  source                  = "../../modules/network-spoke"
  for_each                = var.workers
  name_prefix             = "${var.project}-${var.environment}-${each.value.short}"
  location                = each.value.location
  resource_group_name     = azurerm_resource_group.this.name
  address_space           = each.value.address_space
  worker_subnet_cidr      = cidrsubnet(each.value.address_space, 2, 0)
  bastion_subnet_cidr     = module.networking.bastion_subnet_cidr
  enable_nat_gateway      = var.enable_nat_gateway
  hub_vnet_id             = module.networking.vnet_id
  hub_vnet_name           = module.networking.vnet_name
  hub_resource_group_name = azurerm_resource_group.this.name
  private_dns_zone_names  = module.networking.private_dns_zone_names
  tags                    = local.tags
}

module "storage" {
  source                        = "../../modules/storage"
  name_prefix                   = local.name_prefix
  account_name                  = var.storage_account_name
  location                      = var.location
  resource_group_name           = azurerm_resource_group.this.name
  replication_type              = var.storage_replication_type
  containers                    = local.containers
  reports_container             = var.reports_container
  ocr_results_container         = var.ocr_results_container
  soft_delete_days              = var.blob_soft_delete_days
  ocr_results_retention_days    = var.ocr_results_retention_days
  reports_retention_days        = var.reports_retention_days
  public_network_access_enabled = !var.enable_private_endpoints
  enable_private_endpoint       = var.enable_private_endpoints
  private_endpoint_subnet_id    = module.networking.private_endpoint_subnet_id
  blob_private_dns_zone_id      = lookup(module.networking.private_dns_zone_ids, "blob", null)
  tags                          = local.tags
}

module "service_bus" {
  source                         = "../../modules/service-bus"
  name_prefix                    = local.name_prefix
  namespace_name                 = var.servicebus_namespace_name
  location                       = var.location
  resource_group_name            = azurerm_resource_group.this.name
  sku                            = var.servicebus_sku
  tasks_queue_name               = var.ocr_tasks_queue
  results_queue_name             = var.ocr_results_queue
  tasks_lock_duration            = var.tasks_lock_duration
  tasks_max_delivery_count       = var.tasks_max_delivery_count
  results_max_delivery_count     = var.results_max_delivery_count
  message_ttl                    = var.message_ttl
  enable_private_endpoint        = var.enable_private_endpoints
  public_network_access_enabled  = !var.enable_private_endpoints
  private_endpoint_subnet_id     = module.networking.private_endpoint_subnet_id
  servicebus_private_dns_zone_id = lookup(module.networking.private_dns_zone_ids, "servicebus", null)
  tags                           = local.tags
}

module "leader_vm" {
  source               = "../../modules/linux-vm"
  name                 = "${local.name_prefix}-leader"
  computer_name        = "leader"
  role                 = "leader"
  location             = var.location
  resource_group_name  = azurerm_resource_group.this.name
  subnet_id            = module.networking.leader_subnet_id
  private_ip           = local.leader_private_ip
  size                 = var.leader_vm_size
  zone                 = var.zone
  admin_username       = var.admin_username
  admin_ssh_public_key = var.admin_ssh_public_key
  image                = var.ubuntu_image
  os_disk_sku          = var.os_disk_sku
  os_disk_size_gb      = var.os_disk_size_gb
  tags                 = local.tags
}

module "database_vm" {
  source               = "../../modules/linux-vm"
  name                 = "${local.name_prefix}-database"
  computer_name        = "database"
  role                 = "database"
  location             = var.location
  resource_group_name  = azurerm_resource_group.this.name
  subnet_id            = module.networking.database_subnet_id
  private_ip           = local.database_private_ip
  size                 = var.database_vm_size
  zone                 = var.zone
  admin_username       = var.admin_username
  admin_ssh_public_key = var.admin_ssh_public_key
  image                = var.ubuntu_image
  os_disk_sku          = var.os_disk_sku
  os_disk_size_gb      = var.os_disk_size_gb
  data_disk_size_gb    = var.data_disk_size_gb
  data_disk_sku        = var.data_disk_sku
  tags                 = local.tags
}

module "worker_vm" {
  source               = "../../modules/linux-vm"
  for_each             = var.workers
  name                 = "${var.project}-${var.environment}-${each.value.short}-${each.key}"
  computer_name        = each.key
  role                 = "worker"
  location             = each.value.location
  resource_group_name  = azurerm_resource_group.this.name
  subnet_id            = module.spoke[each.key].worker_subnet_id
  size                 = var.worker_vm_size
  admin_username       = var.admin_username
  admin_ssh_public_key = var.admin_ssh_public_key
  image                = var.ubuntu_image
  os_disk_sku          = var.os_disk_sku
  os_disk_size_gb      = var.os_disk_size_gb
  tags                 = local.tags
}

module "identity" {
  source                 = "../../modules/identity"
  database_principal_id  = module.database_vm.principal_id
  leader_principal_id    = module.leader_vm.principal_id
  worker_names           = local.worker_names
  worker_principal_ids   = { for k, vm in module.worker_vm : k => vm.principal_id }
  storage_account_id     = module.storage.account_id
  container_scopes       = module.storage.container_scopes
  reports_container      = var.reports_container
  ocr_results_container  = var.ocr_results_container
  backup_container       = var.backup_container
  tasks_queue_id         = module.service_bus.tasks_queue_id
  results_queue_id       = module.service_bus.results_queue_id
  operator_principal_ids = var.operator_principal_ids
}

module "monitoring" {
  source                  = "../../modules/monitoring"
  name_prefix             = local.name_prefix
  location                = var.location
  resource_group_name     = azurerm_resource_group.this.name
  resource_group_id       = azurerm_resource_group.this.id
  log_retention_days      = var.log_retention_days
  log_daily_quota_gb      = var.log_daily_quota_gb
  storage_account_id      = module.storage.account_id
  servicebus_namespace_id = module.service_bus.namespace_id
  tasks_queue_name        = module.service_bus.tasks_queue_name
  vm_names                = local.vm_names
  vm_ids = merge({ leader = module.leader_vm.id, database = module.database_vm.id },
  { for k, vm in module.worker_vm : k => vm.id })
  database_vm_name               = "database"
  alert_emails                   = var.alert_emails
  backlog_alert_threshold        = var.backlog_alert_threshold
  vm_availability_alerts_enabled = var.vm_availability_alerts_enabled
  storage_capacity_alert_bytes   = var.storage_capacity_alert_bytes
  monthly_budget_amount          = var.monthly_budget_amount
  budget_start_date              = var.budget_start_date
  tags                           = local.tags
}
