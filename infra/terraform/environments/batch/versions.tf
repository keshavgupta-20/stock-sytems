terraform {
  required_version = ">= 1.9.0, < 2.0.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # Remote state in a separate, pre-created storage account (see ../../README.md,
  # "Bootstrap remote state"). Values come from backend.hcl, never from this file:
  #   terraform init -backend-config=backend.hcl
  backend "azurerm" {}
}
