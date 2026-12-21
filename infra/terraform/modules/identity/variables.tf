variable "database_principal_id" {
  description = "Object id of the database VM's system-assigned identity."
  type        = string
}

variable "leader_principal_id" {
  description = "Object id of the leader VM's system-assigned identity."
  type        = string
}

variable "worker_names" {
  description = "Worker keys (ocrvm-01, ...): known at plan time, used as for_each keys."
  type        = list(string)
}

variable "worker_principal_ids" {
  description = "Map worker key -> object id of its system-assigned identity."
  type        = map(string)
}

variable "storage_account_id" {
  type = string
}

variable "container_scopes" {
  description = "Map container name -> RBAC scope (storage module output)."
  type        = map(string)
}

variable "reports_container" {
  type = string
}

variable "ocr_results_container" {
  type = string
}

variable "backup_container" {
  type = string
}

variable "tasks_queue_id" {
  type = string
}

variable "results_queue_id" {
  type = string
}

variable "operator_principal_ids" {
  description = "Entra object ids of people allowed to read/write blobs from their own machine (migration)."
  type        = list(string)
  default     = []
}
