terraform {
  required_version = ">= 1.7"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
  }
}

# Auth via `az login` (already done) -- the azurerm provider picks up the
# Azure CLI's active session automatically, no service principal needed
# for a personal project like this.
provider "azurerm" {
  features {}
}
