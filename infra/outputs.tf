output "instance_id" {
  description = "ID of the Sentinel EC2 instance."
  value       = aws_instance.sentinel.id
}

output "public_ip" {
  description = "Current public IPv4 address of the Sentinel EC2 instance."
  value       = aws_instance.sentinel.public_ip
}
