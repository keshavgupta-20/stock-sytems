variable "name_prefix" {
  type = string
}

variable "location" {
  type = string
}

variable "resource_group_name" {
  type = string
}

variable "resource_group_id" {
  type = string
}

variable "log_retention_days" {
  type = number
}

variable "log_daily_quota_gb" {
  description = "Daily ingestion cap for Log Analytics (-1 = no cap)."
  type        = number
}

variable "storage_account_id" {
  type = string
}

variable "servicebus_namespace_id" {
  type = string
}

variable "tasks_queue_name" {
  type = string
}

variable "vm_names" {
  description = "Keys of every VM, known at plan time (for_each keys)."
  type        = list(string)
}

variable "vm_ids" {
  description = "Map VM key -> VM resource id."
  type        = map(string)
}

variable "database_vm_name" {
  description = "Key of the database VM in vm_ids (CPU alert)."
  type        = string
}

variable "alert_emails" {
  description = "Addresses for alerts and budget notifications (none = no action group)."
  type        = list(string)
  default     = []
}

variable "backlog_alert_threshold" {
  description = "Alert when ocr-tasks keeps more active messages than this for an hour."
  type        = number
}

variable "vm_availability_alerts_enabled" {
  description = "VMs are deallocated between batches; enable only while a batch runs."
  type        = bool
}

variable "storage_capacity_alert_bytes" {
  type = number
}

variable "monthly_budget_amount" {
  description = "Monthly budget for the resource group in the billing currency (0 = no budget)."
  type        = number
}

variable "budget_start_date" {
  description = "First day of a month, RFC 3339, e.g. 2027-01-01T00:00:00Z."
  type        = string
}

variable "tags" {
  type = map(string)
}
