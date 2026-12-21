variable "name_prefix" {
  description = "Prefix of this spoke's resource names, e.g. stocksectors-batch-sin."
  type        = string
}

variable "location" {
  description = "Azure region of the spoke (a worker region)."
  type        = string
}

variable "resource_group_name" {
  type = string
}

variable "address_space" {
  description = "Spoke VNet address space; must not overlap the hub or other spokes."
  type        = string
}

variable "worker_subnet_cidr" {
  type = string
}

variable "bastion_subnet_cidr" {
  description = "Hub Bastion subnet (SSH source); null = no SSH rule."
  type        = string
  default     = null
}

variable "enable_nat_gateway" {
  type = bool
}

variable "hub_vnet_id" {
  type = string
}

variable "hub_vnet_name" {
  type = string
}

variable "hub_resource_group_name" {
  type = string
}

variable "private_dns_zone_names" {
  description = "Map key -> privatelink zone name in the hub resource group."
  type        = map(string)
  default     = {}
}

variable "tags" {
  type = map(string)
}
