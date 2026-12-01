variable "aws_region" {
  type        = string
  description = "AWS Region for the Sentinel project."
  default     = "ap-southeast-2"
}

variable "aws_account_id" {
  type        = string
  description = "AWS account ID expected for the operator's deployment session."

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "Use a 12-digit AWS account ID."
  }
}

variable "ami_id" {
  type        = string
  description = "Pinned Canonical Ubuntu Server 24.04 LTS amd64 AMI ID in the selected Region."

  validation {
    condition     = can(regex("^ami-[0-9a-f]{17}$", var.ami_id))
    error_message = "Use an AMI ID with 17 lowercase hexadecimal digits."
  }
}

variable "ec2_key_name" {
  type        = string
  description = "Name of the operator's existing EC2 key pair in the selected Region."
  default     = "sentinel-ec2"

  validation {
    condition     = length(trimspace(var.ec2_key_name)) > 0 && var.ec2_key_name == trimspace(var.ec2_key_name)
    error_message = "Use a nonempty EC2 key pair name with no leading or trailing spaces."
  }
}

variable "ssh_cidr" {
  type        = string
  description = "Current public IPv4 address of the operator as a /32 CIDR."

  validation {
    condition = try(
      cidrnetmask(var.ssh_cidr) == "255.255.255.255" &&
      var.ssh_cidr == "${cidrhost(var.ssh_cidr, 0)}/32" &&
      var.ssh_cidr != "0.0.0.0/32",
      false
    )
    error_message = "Use a single canonical IPv4 address with a /32 prefix."
  }
}
