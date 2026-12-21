# Networking, hub (primary region): one VNet with the leader subnet (UI gateway + OCR
# leader), the database subnet (SQLite + API + report files), a private-endpoint subnet and
# Azure Bastion. Worker regions are spokes (modules/network-spoke) peered to this VNet.
# Outbound goes through a NAT Gateway because the subnets do not use Azure's implicit
# default outbound access. No VM has a public IP; no inbound rule opens anything to the
# internet. SSH only from the Bastion subnet; the database API port only from the leader.

resource "azurerm_virtual_network" "this" {
  name                = "${var.name_prefix}-vnet"
  location            = var.location
  resource_group_name = var.resource_group_name
  address_space       = var.address_space
  tags                = var.tags
}

resource "azurerm_subnet" "leader" {
  name                            = "snet-leader"
  resource_group_name             = var.resource_group_name
  virtual_network_name            = azurerm_virtual_network.this.name
  address_prefixes                = [var.leader_subnet_cidr]
  default_outbound_access_enabled = false
}

resource "azurerm_subnet" "database" {
  name                            = "snet-database"
  resource_group_name             = var.resource_group_name
  virtual_network_name            = azurerm_virtual_network.this.name
  address_prefixes                = [var.database_subnet_cidr]
  default_outbound_access_enabled = false
}

resource "azurerm_subnet" "private_endpoints" {
  name                              = "snet-private-endpoints"
  resource_group_name               = var.resource_group_name
  virtual_network_name              = azurerm_virtual_network.this.name
  address_prefixes                  = [var.private_endpoint_subnet_cidr]
  default_outbound_access_enabled   = false
  private_endpoint_network_policies = "Disabled"
}

resource "azurerm_subnet" "bastion" {
  count                = var.enable_bastion ? 1 : 0
  name                 = "AzureBastionSubnet" # name required by Azure
  resource_group_name  = var.resource_group_name
  virtual_network_name = azurerm_virtual_network.this.name
  address_prefixes     = [var.bastion_subnet_cidr]
}

# ---------------------------------------------------------------- network security groups
locals {
  # management traffic may only come from the Bastion subnet
  bastion_source = var.enable_bastion ? var.bastion_subnet_cidr : null
}

resource "azurerm_network_security_group" "leader" {
  name                = "${var.name_prefix}-nsg-leader"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags

  dynamic "security_rule" {
    for_each = local.bastion_source == null ? [] : [1]
    content {
      name                       = "allow-ssh-from-bastion"
      priority                   = 100
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = "22"
      source_address_prefix      = local.bastion_source
      destination_address_prefix = "*"
    }
  }

  # everything else inbound is refused, also from inside the VNets: the UI listens on
  # 127.0.0.1 only and is reached through an SSH tunnel
  security_rule {
    name                       = "deny-all-inbound"
    priority                   = 4000
    direction                  = "Inbound"
    access                     = "Deny"
    protocol                   = "*"
    source_port_range          = "*"
    destination_port_range     = "*"
    source_address_prefix      = "*"
    destination_address_prefix = "*"
  }
}

resource "azurerm_network_security_group" "database" {
  name                = "${var.name_prefix}-nsg-database"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags

  dynamic "security_rule" {
    for_each = local.bastion_source == null ? [] : [1]
    content {
      name                       = "allow-ssh-from-bastion"
      priority                   = 100
      direction                  = "Inbound"
      access                     = "Allow"
      protocol                   = "Tcp"
      source_port_range          = "*"
      destination_port_range     = "22"
      source_address_prefix      = local.bastion_source
      destination_address_prefix = "*"
    }
  }

  # the API (UI requests proxied by the leader, and the leader's /internal/ocr calls)
  security_rule {
    name                       = "allow-api-from-leader"
    priority                   = 110
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = tostring(var.database_api_port)
    source_address_prefix      = var.leader_private_ip
    destination_address_prefix = var.database_private_ip
  }

  security_rule {
    name                       = "deny-all-inbound"
    priority                   = 4000
    direction                  = "Inbound"
    access                     = "Deny"
    protocol                   = "*"
    source_port_range          = "*"
    destination_port_range     = "*"
    source_address_prefix      = "*"
    destination_address_prefix = "*"
  }
}

resource "azurerm_subnet_network_security_group_association" "leader" {
  subnet_id                 = azurerm_subnet.leader.id
  network_security_group_id = azurerm_network_security_group.leader.id
}

resource "azurerm_subnet_network_security_group_association" "database" {
  subnet_id                 = azurerm_subnet.database.id
  network_security_group_id = azurerm_network_security_group.database.id
}

# ---------------------------------------------------------------- outbound (NAT Gateway)
# OS updates, apt/pip packages, Entra ID tokens, Blob Storage and Service Bus. Set
# enable_nat_gateway = false only when an approved firewall / hub route is provided instead
# (then add that route outside this module); without either the VMs have no outbound access.
resource "azurerm_public_ip" "nat" {
  count               = var.enable_nat_gateway ? 1 : 0
  name                = "${var.name_prefix}-pip-nat"
  location            = var.location
  resource_group_name = var.resource_group_name
  allocation_method   = "Static"
  sku                 = "Standard"
  zones               = var.zones
  tags                = var.tags
}

resource "azurerm_nat_gateway" "this" {
  count                   = var.enable_nat_gateway ? 1 : 0
  name                    = "${var.name_prefix}-nat"
  location                = var.location
  resource_group_name     = var.resource_group_name
  sku_name                = "Standard"
  idle_timeout_in_minutes = 10
  zones                   = var.zones
  tags                    = var.tags
}

resource "azurerm_nat_gateway_public_ip_association" "this" {
  count                = var.enable_nat_gateway ? 1 : 0
  nat_gateway_id       = azurerm_nat_gateway.this[0].id
  public_ip_address_id = azurerm_public_ip.nat[0].id
}

resource "azurerm_subnet_nat_gateway_association" "leader" {
  count          = var.enable_nat_gateway ? 1 : 0
  subnet_id      = azurerm_subnet.leader.id
  nat_gateway_id = azurerm_nat_gateway.this[0].id
}

resource "azurerm_subnet_nat_gateway_association" "database" {
  count          = var.enable_nat_gateway ? 1 : 0
  subnet_id      = azurerm_subnet.database.id
  nat_gateway_id = azurerm_nat_gateway.this[0].id
}

# ---------------------------------------------------------------- Bastion (management)
resource "azurerm_public_ip" "bastion" {
  count               = var.enable_bastion ? 1 : 0
  name                = "${var.name_prefix}-pip-bastion"
  location            = var.location
  resource_group_name = var.resource_group_name
  allocation_method   = "Static"
  sku                 = "Standard"
  tags                = var.tags
}

resource "azurerm_bastion_host" "this" {
  count               = var.enable_bastion ? 1 : 0
  name                = "${var.name_prefix}-bastion"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = var.bastion_sku
  # native client (az network bastion ssh/tunnel from the laptop) needs the Standard SKU;
  # Standard also reaches the VMs in the peered worker VNets
  tunneling_enabled = var.bastion_sku == "Standard" ? true : null
  tags              = var.tags

  ip_configuration {
    name                 = "bastion"
    subnet_id            = azurerm_subnet.bastion[0].id
    public_ip_address_id = azurerm_public_ip.bastion[0].id
  }
}

# ---------------------------------------------------------------- private DNS
# Created when private endpoints are enabled, so the VMs resolve the storage account and
# (Premium) Service Bus names to their private addresses.
locals {
  private_zones = var.enable_private_endpoints ? {
    blob       = "privatelink.blob.core.windows.net"
    servicebus = "privatelink.servicebus.windows.net"
  } : {}
}

resource "azurerm_private_dns_zone" "this" {
  for_each            = local.private_zones
  name                = each.value
  resource_group_name = var.resource_group_name
  tags                = var.tags
}

resource "azurerm_private_dns_zone_virtual_network_link" "this" {
  for_each              = local.private_zones
  name                  = "${var.name_prefix}-${each.key}-link"
  resource_group_name   = var.resource_group_name
  private_dns_zone_name = azurerm_private_dns_zone.this[each.key].name
  virtual_network_id    = azurerm_virtual_network.this.id
  registration_enabled  = false
  tags                  = var.tags
}
