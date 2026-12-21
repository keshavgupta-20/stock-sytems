variable "name_prefix" {
  type = string
}

variable "namespace_name" {
  description = "Globally unique namespace name (6-50 characters)."
  type        = string
}

variable "location" {
  type = string
}

variable "resource_group_name" {
  type = string
}

variable "sku" {
  description = "Standard (baseline) or Premium (needed for private endpoints)."
  type        = string
  validation {
    condition     = contains(["Standard", "Premium"], var.sku)
    error_message = "sku must be Standard or Premium."
  }
}

variable "premium_capacity" {
  description = "Messaging units (Premium only)."
  type        = number
  default     = 1
}

variable "tasks_queue_name" {
  type = string
}

variable "results_queue_name" {
  type = string
}

variable "tasks_lock_duration" {
  description = "Peek-Lock duration of a task (ISO 8601, at most PT5M); workers renew it while OCR runs."
  type        = string
}

variable "tasks_max_delivery_count" {
  description = "Deliveries before a task goes to the dead-letter queue."
  type        = number
}

variable "results_max_delivery_count" {
  type = number
}

variable "message_ttl" {
  description = "Message time to live (ISO 8601); expired messages are dead-lettered."
  type        = string
}

variable "enable_private_endpoint" {
  description = "Private endpoint (Premium only; ignored for Standard)."
  type        = bool
}

variable "public_network_access_enabled" {
  description = "Premium with a private endpoint only: close the public endpoint."
  type        = bool
}

variable "private_endpoint_subnet_id" {
  type    = string
  default = null
}

variable "servicebus_private_dns_zone_id" {
  type    = string
  default = null
}

variable "tags" {
  type = map(string)
}
