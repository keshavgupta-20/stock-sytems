variable "name_prefix" {
  description = "Prefix of resource names, e.g. stsec-batch."
  type        = string
}

variable "location" {
  description = "Azure region."
  type        = string
}

variable "resource_group_name" {
  description = "Resource group for the network resources."
  type        = string
}

variable "address_space" {
  description = "VNet address space."
  type        = list(string)
}

variable "leader_subnet_cidr" {
  description = "Subnet of the leader VM (UI gateway + OCR leader)."
  type        = string
}

variable "database_subnet_cidr" {
  description = "Subnet of the database VM (SQLite + API + report files)."
  type        = string
}

variable "leader_private_ip" {
  description = "Fixed private IP of the leader VM (the only source allowed on the API port)."
  type        = string
}

variable "database_private_ip" {
  description = "Fixed private IP of the database VM."
  type        = string
}

variable "database_api_port" {
  description = "Port of the database VM's API (uvicorn)."
  type        = number
}

variable "private_endpoint_subnet_cidr" {
  description = "Subnet for private endpoints (Blob, Premium Service Bus)."
  type        = string
}

variable "bastion_subnet_cidr" {
  description = "AzureBastionSubnet (at least /26)."
  type        = string
}

variable "enable_bastion" {
  description = "Create Azure Bastion for SSH management (recommended)."
  type        = bool
}

variable "bastion_sku" {
  description = "Basic, or Standard (needed for native-client tunnelling from the laptop)."
  type        = string
  validation {
    condition     = contains(["Basic", "Standard"], var.bastion_sku)
    error_message = "bastion_sku must be Basic or Standard."
  }
}

variable "enable_nat_gateway" {
  description = "NAT Gateway for outbound access (updates, packages, Azure APIs)."
  type        = bool
}

variable "enable_private_endpoints" {
  description = "Create the private DNS zones used by private endpoints."
  type        = bool
}

variable "zones" {
  description = "Availability zones for zonal resources (NAT Gateway and its IP); [] = none."
  type        = list(string)
}

variable "tags" {
  description = "Tags for every resource."
  type        = map(string)
}
