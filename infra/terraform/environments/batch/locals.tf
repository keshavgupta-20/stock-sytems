locals {
  # stocksectors-batch-cin
  name_prefix = "${var.project}-${var.environment}-${var.location_short}"

  tags = merge({
    project     = var.project
    environment = var.environment
    managed_by  = "terraform"
    workload    = "annual-report-ocr"
  }, var.extra_tags)

  containers = [var.reports_container, var.ocr_results_container, var.backup_container]

  # fixed private addresses: the database VM's API port is open to the leader's address only
  leader_private_ip   = cidrhost(var.leader_subnet_cidr, 4)
  database_private_ip = cidrhost(var.database_subnet_cidr, 4)

  worker_names = sort(keys(var.workers))

  # every VM, for monitoring (keys known at plan time)
  vm_names = concat(["leader", "database"], local.worker_names)
}
