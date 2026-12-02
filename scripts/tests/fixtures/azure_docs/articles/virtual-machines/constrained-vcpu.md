# Constrained vCPU sizes (trimmed fixture)

| Size type       | Size name              | Disabled vCPUs | Active vCPUs      | Memory, Storage, I/O           |
|-----------------|------------------------|----------------|-------------------|--------------------------------|
| Base (Original) | Standard_E32s_v3       | 0              | **32**            | 256 GiB, 32 Disks, 80,000 IOPs |
| Constrained     | Standard_E32-**16**s_v3| 16             | **16**            | 256 GiB, 32 Disks, 80,000 IOPs |

| Size name               | Active vCPUs | Base size |
|-------------------------|------|------------|
| Standard_E4-2s_v3	      | 4    | E4s_v3     |
| Standard_E32-8s_v3      | 8    | E32s_v3    |
