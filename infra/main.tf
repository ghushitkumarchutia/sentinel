data "aws_ami" "ubuntu" {
  owners = ["099720109477"]

  filter {
    name   = "image-id"
    values = [var.ami_id]
  }

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }

  filter {
    name   = "architecture"
    values = ["x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }

  filter {
    name   = "root-device-type"
    values = ["ebs"]
  }

  filter {
    name   = "state"
    values = ["available"]
  }
}

data "aws_key_pair" "operator" {
  key_name = var.ec2_key_name
}

resource "aws_vpc" "sentinel" {
  cidr_block           = "10.42.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = "sentinel-vpc" }
}

resource "aws_subnet" "public" {
  vpc_id                  = aws_vpc.sentinel.id
  cidr_block              = "10.42.1.0/24"
  map_public_ip_on_launch = false

  tags = { Name = "sentinel-public" }
}

resource "aws_internet_gateway" "sentinel" {
  vpc_id = aws_vpc.sentinel.id

  tags = { Name = "sentinel-igw" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.sentinel.id

  tags = { Name = "sentinel-public" }
}

resource "aws_route" "internet" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.sentinel.id
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id

  depends_on = [aws_route.internet]
}

resource "aws_security_group" "sentinel" {
  name        = "sentinel"
  description = "Operator SSH and outbound web traffic"
  vpc_id      = aws_vpc.sentinel.id

  tags = { Name = "sentinel-sg" }
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  security_group_id = aws_security_group.sentinel.id
  description       = "SSH from the operator IPv4 address"
  cidr_ipv4         = var.ssh_cidr
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22

  tags = { Name = "sentinel-ssh" }
}

resource "aws_vpc_security_group_egress_rule" "web" {
  for_each = { http = 80, https = 443 }

  security_group_id = aws_security_group.sentinel.id
  description       = "Outbound ${upper(each.key)}"
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = each.value
  to_port           = each.value

  tags = { Name = "sentinel-${each.key}-egress" }
}

resource "aws_instance" "sentinel" {
  ami                         = data.aws_ami.ubuntu.id
  instance_type               = "t3.small"
  subnet_id                   = aws_subnet.public.id
  associate_public_ip_address = true
  key_name                    = data.aws_key_pair.operator.key_name
  vpc_security_group_ids      = [aws_security_group.sentinel.id]

  credit_specification {
    cpu_credits = "standard"
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = 20
    encrypted             = true
    delete_on_termination = true
  }

  volume_tags = merge(local.project_tags, { Name = "sentinel-root" })
  tags        = { Name = "sentinel" }

  depends_on = [
    aws_route_table_association.public,
    aws_vpc_security_group_ingress_rule.ssh,
    aws_vpc_security_group_egress_rule.web,
  ]
}
