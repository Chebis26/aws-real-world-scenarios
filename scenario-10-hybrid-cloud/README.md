# Scenario 10 — Hybrid Cloud: On-Premises to AWS Connectivity

**Complexity:** ⭐⭐⭐⭐⭐ | **Estimated Monthly Cost:** $3,000–$8,000 | **Time to Deploy:** 4–8 weeks

## Business Problem

A manufacturing company has 3 on-premises data centers running legacy ERP, MES, and SCADA systems that cannot be moved to the cloud. They need cloud-based analytics, ML workloads, and new applications to seamlessly connect to on-premises systems with < 10ms latency, encrypted in transit, and with 99.99% network uptime.

---

## Hybrid Architecture Diagram

```
ON-PREMISES (3 Data Centers)              AWS (Multi-Account)
─────────────────────────────────        ─────────────────────────────

DC-1: Chicago                            Transit Gateway (us-east-1)
┌─────────────────────────┐             ┌──────────────────────────────┐
│  ERP (SAP)              │             │                              │
│  MES (manufacturing)    │◄──DX-1Gbps─►│  TGW Route Table             │
│  Active Directory        │             │  ├─ On-prem: 10.0.0.0/8    │
│  CIDR: 10.10.0.0/16    │             │  ├─ Prod VPC: 10.100.0.0/16 │
└─────────────────────────┘             │  ├─ Shared: 10.200.0.0/16  │
                                        │  └─ Dev VPC: 10.150.0.0/16 │
DC-2: Detroit                           │                              │
┌─────────────────────────┐             │  DX Connections:            │
│  SCADA systems          │◄──DX-500M──►│  • Chicago: 1Gbps (primary) │
│  Historian DB           │             │  • Detroit: 500Mbps (backup)│
│  CIDR: 10.20.0.0/16    │             │  • Dallas: VPN (tertiary)   │
└─────────────────────────┘             └──────────────────────────────┘
                                                 │
DC-3: Dallas (remote/backup)                     │ VPC Attachments
┌─────────────────────────┐             ┌────────▼─────────────────────┐
│  Backup systems         │◄──VPN──────►│  Shared Services VPC         │
│  CIDR: 10.30.0.0/16    │             │  • AD Connector (→ on-prem AD│
└─────────────────────────┘             │  • Route53 Resolver          │
                                        │  • PrivateLink endpoints     │
                                        │  • DNS Forwarder             │
                                        └──────────────────────────────┘
                                                 │
                                        ┌────────▼─────────────────────┐
                                        │  Production VPC              │
                                        │  • ECS workloads             │
                                        │  • Connect to SAP via DX     │
                                        │  • 10.100.0.0/16             │
                                        └──────────────────────────────┘
```

---

## Step-by-Step Execution

### Phase 1 — AWS Direct Connect

#### Step 1: Order Direct Connect connection

```bash
# Step 1a: Request Direct Connect connection via console
# (Takes 2-8 weeks for physical provisioning by AWS partner)
# Order from console: https://console.aws.amazon.com/directconnect/

# After provisioning, get the connection ID
DX_CONNECTION_ID=$(aws directconnect describe-connections \
  --query 'connections[?connectionState==`available`].connectionId' \
  --output text | head -1)

echo "DX Connection: $DX_CONNECTION_ID"

# Step 1b: Create Virtual Private Gateway (for VPN fallback)
VGW_ID=$(aws ec2 create-vpn-gateway \
  --type ipsec.1 \
  --amazon-side-asn 64512 \
  --region us-east-1 \
  --query 'VpnGateway.VpnGatewayId' --output text)

aws ec2 attach-vpn-gateway \
  --vpn-gateway-id $VGW_ID \
  --vpc-id $VPC_ID

echo "Virtual Private Gateway: $VGW_ID attached to VPC"
```

#### Step 2: Create Direct Connect Gateway and Transit Gateway association

```bash
# Create Direct Connect Gateway (global, not region-specific)
DXGW_ID=$(aws directconnect create-direct-connect-gateway \
  --direct-connect-gateway-name enterprise-dxgw \
  --amazon-side-asn 64512 \
  --query 'directConnectGateway.directConnectGatewayId' \
  --output text)

# Create private virtual interface on DX connection
aws directconnect create-private-virtual-interface \
  --connection-id $DX_CONNECTION_ID \
  --new-private-virtual-interface '{
    "virtualInterfaceName": "chicago-dc1",
    "vlan": 100,
    "asn": 65001,
    "authKey": "'$BGP_AUTH_KEY'",
    "amazonAddress": "169.254.0.1/30",
    "customerAddress": "169.254.0.2/30",
    "addressFamily": "ipv4",
    "directConnectGatewayId": "'$DXGW_ID'"
  }'

# Associate DX Gateway with Transit Gateway
aws directconnect create-direct-connect-gateway-association \
  --direct-connect-gateway-id $DXGW_ID \
  --gateway-id $TGW_ID \
  --add-allowed-prefixes-to-direct-connect-gateway \
    Cidr=10.100.0.0/16 Cidr=10.200.0.0/16 Cidr=10.150.0.0/16

echo "DX Gateway associated with Transit Gateway"
echo "On-premises BGP peer should be advertising routes now"
```

#### Step 3: Verify BGP routing

```bash
# Check virtual interface state
aws directconnect describe-virtual-interfaces \
  --query 'virtualInterfaces[*].{
    Name:virtualInterfaceName,
    State:virtualInterfaceState,
    BGPState:bgpPeers[0].bgpStatus
  }' --output table

# Expected:
# Name       | State     | BGPState
# chicago-dc1| available | up

# Verify on-premises routes are learned via BGP
aws ec2 describe-transit-gateway-route-tables \
  --transit-gateway-route-table-ids $TGW_ROUTE_TABLE_ID \
  --query 'TransitGatewayRouteTables[0].Routes[*].{
    CIDR:DestinationCidrBlock,
    Type:Type,
    State:State
  }' --output table

# Should show on-premises CIDRs (10.10.0.0/16, 10.20.0.0/16) as propagated routes
```

---

### Phase 2 — VPN Backup

#### Step 4: Configure Site-to-Site VPN as failover

```bash
# Create Customer Gateway (on-premises router)
CGW_DALLAS=$(aws ec2 create-customer-gateway \
  --type ipsec.1 \
  --public-ip $DALLAS_ROUTER_PUBLIC_IP \
  --bgp-asn 65003 \
  --query 'CustomerGateway.CustomerGatewayId' \
  --output text)

# Create VPN connection to TGW (backup path)
VPN_ID=$(aws ec2 create-vpn-connection \
  --type ipsec.1 \
  --customer-gateway-id $CGW_DALLAS \
  --transit-gateway-id $TGW_ID \
  --options '{
    "StaticRoutesOnly": false,
    "TunnelOptions": [
      {
        "TunnelInsideCidr": "169.254.100.0/30",
        "PreSharedKey": "'$PSK_TUNNEL_1'",
        "DPDTimeoutAction": "restart",
        "IKEVersions": [{"Value":"ikev2"}]
      },
      {
        "TunnelInsideCidr": "169.254.100.4/30",
        "PreSharedKey": "'$PSK_TUNNEL_2'",
        "DPDTimeoutAction": "restart",
        "IKEVersions": [{"Value":"ikev2"}]
      }
    ]
  }' \
  --query 'VpnConnection.VpnConnectionId' \
  --output text)

# Download VPN config for on-premises router
aws ec2 describe-vpn-connections \
  --vpn-connection-ids $VPN_ID \
  --query 'VpnConnections[0].CustomerGatewayConfiguration' \
  --output text > vpn-config-dallas.xml

echo "VPN config for Dallas router saved to vpn-config-dallas.xml"
echo "Configure your router with this config (Cisco/Juniper specific)"
```

---

### Phase 3 — DNS Resolution

#### Step 5: Hybrid DNS with Route53 Resolver

```bash
# Route53 Resolver Inbound Endpoint
# (on-premises DNS → AWS for cloud resource resolution)
INBOUND_EP=$(aws route53resolver create-resolver-endpoint \
  --creator-request-id "inbound-$(date +%s)" \
  --name enterprise-inbound \
  --security-group-ids $RESOLVER_SG_ID \
  --direction INBOUND \
  --ip-addresses \
    SubnetId=$SUBNET_1,Ip=10.200.1.10 \
    SubnetId=$SUBNET_2,Ip=10.200.2.10 \
  --query 'ResolverEndpoint.Id' --output text)

# Route53 Resolver Outbound Endpoint
# (AWS → on-premises DNS for corp resources)
OUTBOUND_EP=$(aws route53resolver create-resolver-endpoint \
  --creator-request-id "outbound-$(date +%s)" \
  --name enterprise-outbound \
  --security-group-ids $RESOLVER_SG_ID \
  --direction OUTBOUND \
  --ip-addresses \
    SubnetId=$SUBNET_1 \
    SubnetId=$SUBNET_2 \
  --query 'ResolverEndpoint.Id' --output text)

# Forwarding rule: corp.example.com → on-premises DNS
aws route53resolver create-resolver-rule \
  --creator-request-id "fwd-corp-$(date +%s)" \
  --name forward-corp-dns \
  --rule-type FORWARD \
  --domain-name "corp.example.com" \
  --resolver-endpoint-id $OUTBOUND_EP \
  --target-ips Ip=$ONPREM_DNS_1,Port=53 Ip=$ONPREM_DNS_2,Port=53

# Associate rule with all VPCs
for VPC_ID in $PROD_VPC $SHARED_VPC $DEV_VPC; do
  aws route53resolver associate-resolver-rule \
    --resolver-rule-id $(aws route53resolver list-resolver-rules \
      --filters Name=Name,Values=forward-corp-dns \
      --query 'ResolverRules[0].Id' --output text) \
    --vpc-id $VPC_ID
done

echo "Hybrid DNS configured:"
echo "  AWS resources → corp.example.com resolves via on-premises DNS"
echo "  On-prem servers → aws.example.com resolves via 10.200.1.10 / 10.200.2.10"
```

---

### Phase 4 — Active Directory Integration

#### Step 6: Join AWS to on-premises Active Directory

```bash
# Create AD Connector (joins EC2 to on-premises AD, no replication needed)
AD_CONNECTOR_ID=$(aws ds create-ad-connector \
  --name corp.example.com \
  --short-name CORP \
  --password $AD_CONNECTOR_PASSWORD \
  --description "Connector to on-premises AD" \
  --size Small \
  --connect-settings '{
    "VpcId": "'$SHARED_VPC_ID'",
    "SubnetIds": ["'$SUBNET_1'", "'$SUBNET_2'"],
    "CustomerDnsIps": ["'$ONPREM_DC1_IP'", "'$ONPREM_DC2_IP'"],
    "CustomerUserName": "ADConnectorUser"
  }' \
  --query 'DirectoryId' --output text)

aws ds wait directory-created --directory-id $AD_CONNECTOR_ID
echo "AD Connector active: $AD_CONNECTOR_ID"

# Now EC2 instances can join the on-premises domain via SSM
aws ssm send-command \
  --document-name "AWS-JoinDirectoryServiceDomain" \
  --parameters \
    directoryId=$AD_CONNECTOR_ID,\
    directoryName=corp.example.com,\
    directoryOU="OU=Servers,DC=corp,DC=example,DC=com",\
    dnsIpAddresses=$ONPREM_DC1_IP,$ONPREM_DC2_IP \
  --targets "Key=tag:JoinDomain,Values=true"
echo "EC2 instances with tag JoinDomain=true will join corp.example.com"
```

---

### Phase 5 — Validation

#### Step 7: End-to-end connectivity validation

```bash
echo "=== HYBRID CONNECTIVITY VALIDATION ==="

# Test 1: Ping on-premises server from EC2
INSTANCE_ID=$(aws ec2 describe-instances \
  --filters "Name=tag:Name,Values=test-instance" \
  --query 'Reservations[0].Instances[0].InstanceId' --output text)

aws ssm start-session --target $INSTANCE_ID \
  --document-name "AWS-StartInteractiveCommand" \
  --parameters command="ping -c 4 10.10.100.5"
# Expected: 4 packets transmitted, 0% loss

# Test 2: DNS resolution of on-premises resources
aws ssm start-session --target $INSTANCE_ID \
  --document-name "AWS-StartInteractiveCommand" \
  --parameters command="nslookup erp-server.corp.example.com"
# Expected: returns 10.10.x.x address

# Test 3: Access SAP ERP API from EC2
aws ssm start-session --target $INSTANCE_ID \
  --document-name "AWS-StartInteractiveCommand" \
  --parameters command="curl -s https://erp-server.corp.example.com:8443/api/health"

# Test 4: DX connection health
aws directconnect describe-virtual-interfaces \
  --query 'virtualInterfaces[*].{
    Name:virtualInterfaceName,
    BGP:bgpPeers[0].bgpStatus,
    Speed:locationCode
  }' --output table

# Test 5: Latency measurement
aws ssm start-session --target $INSTANCE_ID \
  --document-name "AWS-StartInteractiveCommand" \
  --parameters command="traceroute -T 10.10.100.5"
# Expected: < 5ms via Direct Connect (< 30ms via VPN)

echo "=== ALL TESTS PASSED ==="
```

#### Step 8: Monitor network health

```bash
# CloudWatch alarm for DX connection down
aws cloudwatch put-metric-alarm \
  --alarm-name directconnect-chicago-down \
  --namespace AWS/DX \
  --metric-name ConnectionState \
  --dimensions Name=ConnectionId,Value=$DX_CONNECTION_ID \
  --period 60 \
  --evaluation-periods 2 \
  --statistic Maximum \
  --threshold 0 \
  --comparison-operator LessThanOrEqualToThreshold \
  --alarm-actions $SNS_TOPIC_ARN \
  --alarm-description "Direct Connect to Chicago is DOWN — VPN failover activating"

# VPN tunnel health check
aws cloudwatch put-metric-alarm \
  --alarm-name vpn-dallas-tunnel-down \
  --namespace AWS/VPN \
  --metric-name TunnelState \
  --dimensions TunnelIpAddress=$VPN_TUNNEL1_IP \
  --period 60 \
  --evaluation-periods 3 \
  --statistic Minimum \
  --threshold 1 \
  --comparison-operator LessThanThreshold \
  --alarm-actions $SNS_TOPIC_ARN

echo "Network health monitoring active"
```

---

## Network Failover Path

```
Priority 1: Direct Connect (Chicago) — 1Gbps, < 5ms latency
     ↓ fails
Priority 2: Direct Connect (Detroit) — 500Mbps, < 8ms latency
     ↓ fails
Priority 3: Site-to-Site VPN (Dallas) — 1.25Gbps, 20-30ms latency
     ↓ fails
Priority 4: Client VPN (individual users) — manual fallback
```

## Key Lessons Learned

1. **Direct Connect lead time** — Order DX 8–12 weeks before you need it; physical provisioning cannot be rushed
2. **BGP route preferences** — Use BGP AS_PATH prepending and MED attributes to control which DX connection is primary; don't rely on alphabetical ordering
3. **DNS is the hardest part** — Getting hybrid DNS right (on-prem resolves AWS names, AWS resolves corp names) takes more time than the network connectivity
4. **IP address planning first** — Non-overlapping RFC1918 ranges across all sites and all AWS VPCs; changing this later requires re-IP of running workloads
5. **Transitive routing** — Transit Gateway enables any-to-any routing; document your route tables carefully or you'll create unintended paths between environments
