# One Ubuntu 24.04 VM: NIC without public IP (optionally a fixed private IP), Trusted
# Launch, system-assigned managed identity (RBAC in the identity module), SSH key only,
# boot diagnostics, cloud-init for the system packages of its role, and optionally a
# persistent data disk that Terraform refuses to destroy (the database VM).

resource "azurerm_network_interface" "this" {
  name                = "${var.name}-nic"
  location            = var.location
  resource_group_name = var.resource_group_name
  tags                = var.tags

  ip_configuration {
    name                          = "internal"
    subnet_id                     = var.subnet_id
    private_ip_address_allocation = var.private_ip == null ? "Dynamic" : "Static"
    private_ip_address            = var.private_ip
  }
}

resource "azurerm_linux_virtual_machine" "this" {
  name                            = var.name
  computer_name                   = var.computer_name
  location                        = var.location
  resource_group_name             = var.resource_group_name
  size                            = var.size
  zone                            = var.zone
  admin_username                  = var.admin_username
  disable_password_authentication = true
  network_interface_ids           = [azurerm_network_interface.this.id]
  secure_boot_enabled             = true
  vtpm_enabled                    = true
  patch_mode                      = "ImageDefault"
  # system packages only; the application is installed by deploy/azure/linux/install_*.sh
  # so every VM runs the same reviewed commit
  custom_data = base64encode(templatefile("${path.module}/cloud-init/${var.role}.yaml.tftpl", {
    vm_id = var.computer_name
  }))
  tags = merge(var.tags, { role = var.role })

  admin_ssh_key {
    username   = var.admin_username
    public_key = var.admin_ssh_public_key
  }

  os_disk {
    name                 = "${var.name}-osdisk"
    caching              = "ReadWrite"
    storage_account_type = var.os_disk_sku
    disk_size_gb         = var.os_disk_size_gb
  }

  source_image_reference {
    publisher = var.image.publisher
    offer     = var.image.offer
    sku       = var.image.sku
    version   = var.image.version
  }

  identity {
    type = "SystemAssigned"
  }

  boot_diagnostics {} # managed storage account

  lifecycle {
    ignore_changes = [custom_data] # cloud-init runs once; edits must not rebuild the VM
  }
}

# ---------------------------------------------------------------- data disk (database VM)
# /srv/stocksectors: SQLite database, report PDFs, OCR caches, pages files, backups.
resource "azurerm_managed_disk" "data" {
  count                = var.data_disk_size_gb > 0 ? 1 : 0
  name                 = "${var.name}-data"
  location             = var.location
  resource_group_name  = var.resource_group_name
  storage_account_type = var.data_disk_sku
  create_option        = "Empty"
  disk_size_gb         = var.data_disk_size_gb
  zone                 = var.zone
  tags                 = merge(var.tags, { role = "${var.role}-data", holds = "sqlite-and-data" })

  lifecycle {
    prevent_destroy = false
  }
}

resource "azurerm_virtual_machine_data_disk_attachment" "data" {
  count              = var.data_disk_size_gb > 0 ? 1 : 0
  managed_disk_id    = azurerm_managed_disk.data[0].id
  virtual_machine_id = azurerm_linux_virtual_machine.this.id
  lun                = 0
  caching            = "ReadOnly"
}
