variable "name" {
  description = "Azure resource name of the VM, e.g. stocksectors-batch-cin-database."
  type        = string
}

variable "computer_name" {
  description = "Host name (also the worker / leader id), e.g. ocrvm-01."
  type        = string
}

variable "role" {
  description = "leader, database or worker: selects the cloud-init template."
  type        = string
  validation {
    condition     = contains(["leader", "database", "worker"], var.role)
    error_message = "role must be leader, database or worker."
  }
}

variable "location" {
  type = string
}

variable "resource_group_name" {
  type = string
}

variable "subnet_id" {
  type = string
}

variable "private_ip" {
  description = "Fixed private IP (null = dynamic)."
  type        = string
  default     = null
}

variable "size" {
  type = string
}

variable "zone" {
  description = "Availability zone (null = regional)."
  type        = string
  default     = null
}

variable "admin_username" {
  type = string
}

variable "admin_ssh_public_key" {
  type = string
}

variable "image" {
  type = object({ publisher = string, offer = string, sku = string, version = string })
}

variable "os_disk_sku" {
  type = string
}

variable "os_disk_size_gb" {
  type = number
}

variable "data_disk_size_gb" {
  description = "0 = no data disk."
  type        = number
  default     = 0
}

variable "data_disk_sku" {
  type    = string
  default = "Premium_LRS"
}

variable "tags" {
  type = map(string)
}
