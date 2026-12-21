variable "name_prefix" {
  type = string
}

variable "account_name" {
  description = "Globally unique storage account name (3-24 lower-case letters and digits)."
  type        = string
  validation {
    condition     = can(regex("^[a-z0-9]{3,24}$", var.account_name))
    error_message = "account_name: 3-24 lower-case letters and digits."
  }
}

variable "location" {
  type = string
}

variable "resource_group_name" {
  type = string
}

variable "replication_type" {
  description = "LRS, ZRS, GRS ... (ZRS keeps data through a zone outage in Central India)."
  type        = string
}

variable "containers" {
  description = "Private containers to create."
  type        = list(string)
}

variable "reports_container" {
  type = string
}

variable "ocr_results_container" {
  type = string
}

variable "soft_delete_days" {
  description = "Blob and container soft-delete retention."
  type        = number
}

variable "ocr_results_retention_days" {
  description = "Delete OCR result blobs older than this (0 = keep)."
  type        = number
}

variable "reports_retention_days" {
  description = "Delete source PDF part blobs older than this (0 = keep). Local copies stay on the data disk."
  type        = number
}

variable "public_network_access_enabled" {
  description = "Keep the public endpoint (Entra ID auth still required). Set false only when the private endpoint is enabled and tested."
  type        = bool
}

variable "enable_private_endpoint" {
  type = bool
}

variable "private_endpoint_subnet_id" {
  type    = string
  default = null
}

variable "blob_private_dns_zone_id" {
  type    = string
  default = null
}

variable "tags" {
  type = map(string)
}
