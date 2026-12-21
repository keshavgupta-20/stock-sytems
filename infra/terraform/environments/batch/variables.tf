# ------------------------------------------------------------------ subscription / naming
variable "subscription_id" {
  description = "Target subscription (from terraform.tfvars or TF_VAR_subscription_id)."
  type        = string
}

variable "project" {
  type    = string
  default = "stocksectors"
}

variable "environment" {
  type    = string
  default = "batch"
}

variable "location" {
  description = "Primary region: leader VM, database VM, storage, Service Bus, Bastion, monitoring."
  type        = string
  default     = "centralindia"
}

variable "location_short" {
  type    = string
  default = "cin"
}

variable "resource_group_name" {
  type    = string
  default = "rg-stocksectors-batch-cin"
}

variable "extra_tags" {
  type    = map(string)
  default = {}
}

# ------------------------------------------------------------------ network (hub, primary region)
variable "address_space" {
  type    = list(string)
  default = ["10.40.0.0/22"]
}

variable "leader_subnet_cidr" {
  type    = string
  default = "10.40.0.0/27"
}

variable "database_subnet_cidr" {
  type    = string
  default = "10.40.0.32/27"
}

variable "private_endpoint_subnet_cidr" {
  type    = string
  default = "10.40.0.128/27"
}

variable "bastion_subnet_cidr" {
  description = "AzureBastionSubnet: at least /26."
  type        = string
  default     = "10.40.1.0/26"
}

variable "enable_bastion" {
  description = "Azure Bastion for SSH (no public IP on any VM)."
  type        = bool
  default     = true
}

variable "bastion_sku" {
  description = "Standard: native client (az network bastion ssh/tunnel) and VMs in peered VNets."
  type        = string
  default     = "Standard"
}

variable "enable_nat_gateway" {
  description = "Outbound internet per region (packages, Azure APIs); subnets have default outbound access off."
  type        = bool
  default     = true
}

variable "enable_private_endpoints" {
  description = "Private endpoint for Blob (and Service Bus on Premium); public network access is then off."
  type        = bool
  default     = true
}

variable "database_api_port" {
  type    = number
  default = 8000
}

# ------------------------------------------------------------------ OCR workers (one region each)
variable "workers" {
  description = "OCR workers: key = host name; each gets its own VNet in its region, peered to the hub."
  type = map(object({
    location      = string
    short         = string
    address_space = string
  }))
  default = {
    "ocrvm-01" = { location = "southindia", short = "sin", address_space = "10.41.0.0/24" }
    "ocrvm-02" = { location = "eastasia", short = "eas", address_space = "10.42.0.0/24" }
  }
}

# ------------------------------------------------------------------ storage
variable "storage_account_name" {
  description = "Globally unique, 3-24 lower-case letters/digits, e.g. ststocksectorscin01."
  type        = string
}

variable "storage_replication_type" {
  type    = string
  default = "LRS"
}

variable "reports_container" {
  type    = string
  default = "annual-reports"
}

variable "ocr_results_container" {
  type    = string
  default = "ocr-results"
}

variable "backup_container" {
  type    = string
  default = "processing-backups"
}

variable "blob_soft_delete_days" {
  type    = number
  default = 14
}

variable "ocr_results_retention_days" {
  description = "OCR result blobs are deleted after this many days (the database VM keeps its own cache)."
  type        = number
  default     = 30
}

variable "reports_retention_days" {
  description = "Uploaded PDF parts are deleted after this many days (the database VM keeps the PDFs)."
  type        = number
  default     = 30
}

# ------------------------------------------------------------------ service bus
variable "servicebus_namespace_name" {
  description = "Globally unique namespace name, e.g. sb-stocksectors-cin-01."
  type        = string
}

variable "servicebus_sku" {
  description = "Standard is enough for this workload; Premium only if a private endpoint is required."
  type        = string
  default     = "Standard"
}

variable "ocr_tasks_queue" {
  type    = string
  default = "ocr-tasks"
}

variable "ocr_results_queue" {
  type    = string
  default = "ocr-results"
}

variable "tasks_lock_duration" {
  type    = string
  default = "PT5M"
}

variable "tasks_max_delivery_count" {
  description = "Deliveries of one task before it is dead-lettered (each renewal-lost or crash counts)."
  type        = number
  default     = 6
}

variable "results_max_delivery_count" {
  type    = number
  default = 10
}

variable "message_ttl" {
  type    = string
  default = "P7D"
}

# ------------------------------------------------------------------ VMs (all Ubuntu 24.04)
variable "leader_vm_size" {
  description = "Leader: UI gateway + OCR leader (light)."
  type        = string
  default     = "Standard_D2s_v5" # 2 vCPU / 8 GiB
}

variable "database_vm_size" {
  description = "Database: SQLite + API + downloads, text extraction, validation, merge, import."
  type        = string
  default     = "Standard_D2s_v5" # 2 vCPU / 8 GiB
}

variable "worker_vm_size" {
  type    = string
  default = "Standard_D4s_v5" # 4 vCPU / 16 GiB
}

variable "zone" {
  description = "Availability zone for the primary-region VMs and data disk; null = regional."
  type        = string
  default     = null
}

variable "admin_username" {
  type    = string
  default = "stockadmin"
}

variable "admin_ssh_public_key" {
  description = "OpenSSH public key (ssh-ed25519 / ssh-rsa ...). Public half only."
  type        = string
  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp256) ", var.admin_ssh_public_key))
    error_message = "admin_ssh_public_key must be an OpenSSH public key, not a private key."
  }
}

variable "ubuntu_image" {
  type = object({ publisher = string, offer = string, sku = string, version = string })
  default = {
    publisher = "Canonical"
    offer     = "ubuntu-24_04-lts"
    sku       = "server"
    version   = "latest"
  }
}

variable "os_disk_sku" {
  type    = string
  default = "Premium_LRS"
}

variable "os_disk_size_gb" {
  type    = number
  default = 64
}

variable "data_disk_size_gb" {
  description = "Database VM data disk: SQLite DB, PDFs, OCR caches, pages files, local backups."
  type        = number
  default     = 128
}

variable "data_disk_sku" {
  type    = string
  default = "Premium_LRS"
}

variable "operator_principal_ids" {
  description = "Entra object ids allowed blob access from their own machine (migration uploads)."
  type        = list(string)
  default     = []
}

# ------------------------------------------------------------------ monitoring / cost
variable "log_retention_days" {
  type    = number
  default = 30
}

variable "log_daily_quota_gb" {
  type    = number
  default = 1
}

variable "alert_emails" {
  type    = list(string)
  default = []
}

variable "backlog_alert_threshold" {
  type    = number
  default = 500
}

variable "vm_availability_alerts_enabled" {
  description = "VMs are deallocated between batches: turn on only while a batch runs."
  type        = bool
  default     = false
}

variable "storage_capacity_alert_bytes" {
  type    = number
  default = 107374182400 # 100 GiB
}

variable "monthly_budget_amount" {
  description = "Monthly budget in the billing currency; 0 = none."
  type        = number
  default     = 0
}

variable "budget_start_date" {
  description = "First day of the current or a future month, e.g. 2027-01-01T00:00:00Z."
  type        = string
  default     = "2027-01-01T00:00:00Z"
}
