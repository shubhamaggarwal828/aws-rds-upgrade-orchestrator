# AWS RDS Blue/Green Upgrade Engine

A robust, enterprise-grade orchestration utility for automating major and minor version upgrades of AWS RDS and Aurora PostgreSQL databases using Blue/Green deployments. The engine natively intercepts and corrects common failure vectors (such as starved replication settings, Babelfish compatibility, hardcoded buffers, and uncopied auto-scaling rules) and provides a safety-net rollback handler.

---

## 1. System Components

The codebase consists of three primary entry points:

### 🚀 `main.py`
The central orchestration pipeline. It coordinates the lifecycle of the upgrade across four main phases:
1. **Phase 1: Pre-Flight & Audit**: Detects engine topology (instance vs cluster), generates target parameter groups, validates migration paths, takes pre-upgrade DB snapshots, and reboots target nodes to activate replication requirements.
2. **Phase 2: Deployment Gateway**: Triggers the AWS Blue/Green environment creation with custom target parameter groups and monitors sync status.
3. **Phase 3: Staging & Restoration**: Recovers and attaches configurations that AWS Blue/Green does not copy natively (e.g., Application Auto-Scaling policies).
4. **Phase 4: Cutover Gateway**: Evaluates replication lag thresholds, coordinates switchover DNS swaps, deletes deployment records, and powers down the old instance to save costs.

### 🛡️ `doomsday.py`
The emergency recovery protocol. If a switchover succeeds but the application fails to function on the new engine (or if a switchover becomes stuck), AWS locks the database namespaces and makes manual recovery extremely difficult. `doomsday.py` performs the following safety operations:
1. **Unlocks Database Namespaces**: Deletes the blocking Blue/Green deployment record without deleting the database instances.
2. **Namespace Collision Clean-up**: Renames the broken Green database (e.g., `db-identifier` -> `db-identifier-failed-upgrade`).
3. **Primary Recovery**: Renames the original Blue database (archived as `db-identifier-old1`) back to its primary production namespace (`db-identifier`).

### 📊 `generate_summary.py`
An audit report compiler. The upgrade engine outputs massive, raw JSON audit logs containing every parameter and resource configuration (400KB+ each). `generate_summary.py` parses these reports, computes differences between source and target settings, applies length truncation to prevent table alignment breaks, and generates a structured Markdown summary report.

---

## 2. Directory & Code Architecture

```
.
├── main.py                     # Primary upgrade execution script
├── doomsday.py                 # Emergency restoration rollback script
├── generate_summary.py         # JSON report parser and summary markdown compiler
├── test_plan.md                # Test execution matrix & edge-case setup scripts
├── core/                       # Core orchestration component library
│   ├── aws_client.py           # Standardized AWS API communications wrapper
│   ├── detector.py             # Engine, class, and PG family environment discovery
│   ├── param_manager.py        # Safety parameters logic and carryovers manager
│   ├── rebooter.py             # Cluster & instance reboot orchestration
│   ├── reporter.py             # Raw JSON audit log generator
│   ├── snapshotter.py          # Pre-flight data-safety snapshot manager
│   ├── deployer.py             # Blue/Green deployment creation & tracking gateway
│   ├── stager.py               # Auto-scaling and policy migration manager
│   └── switcher.py             # Replication lag monitor & DNS switchover coordinator
└── upgrade_reports/            # Generated raw JSONs and compiled Markdown summaries
```

---

## 3. Modification & Extensibility Guide

Use this guide when updating parameters, changing upgrade checks, or adjusting stager rules:

### A. Modifying Parameter Group Adjustments & Carryovers
All parameter checks, defaults, and override rules are defined inside `core/param_manager.py`.

* **To enforce a new parameter value for all targets**:
  Add it to the `STATIC_ENFORCEMENTS` dictionary inside `ParameterManager`:
  ```python
  STATIC_ENFORCEMENTS = {
      'rds.logical_replication': '1',
      'new_parameter_name': 'desired_value',  # <-- Add here
  }
  ```
* **To increase a threshold check**:
  Add or edit items in the `MINIMUM_THRESHOLDS` dictionary:
  ```python
  MINIMUM_THRESHOLDS = {
      'max_replication_slots': 20,
      'my_custom_limit': 100,  # <-- Add here
  }
  ```
* **To pass a parameter value unmodified from the old PG to the new PG**:
  Add the parameter name to the list `CARRY_OVER_PARAMS`:
  ```python
  CARRY_OVER_PARAMS = [
      'shared_preload_libraries',
      'my_app_specific_parameter',  # <-- Add here
  ]
  ```

### B. Changing Staging Policies (E.g., Migrating Alarm Rules or Security Groups)
AWS Blue/Green does not carry over secondary resources. The restoration logic is located in `core/stager.py`.

* **To add a new resource migration rule (e.g. migrating CloudWatch Alarms)**:
  1. Add a method inside `StagingManager`:
     ```python
     def restore_cloudwatch_alarms(self, source_id, target_id):
         # Fetch alarms associated with source_id
         # Put alarms onto target_id using self.aws.cloudwatch
         pass
     ```
  2. Invoke it from `restore_scaling_policies` in `core/stager.py`:
     ```python
     def restore_scaling_policies(self, state, bg_deployment_id):
         # ... Existing auto-scaling logic ...
         self.restore_cloudwatch_alarms(state['identifier'], green_id)
     ```

### C. Altering Rollback Targets
The fallback parameters are defined inside `doomsday.py` under the `__main__` entrypoint:
```python
if __name__ == "__main__":
    TARGET_DB = "test-aurora-multi"   # Change this to target database identifier
    IS_AURORA_CLUSTER = True          # True for Aurora Cluster, False for standard RDS
    AWS_REGION = "us-east-1"          # Set specific region or None for default profile
```

---

## 4. Setup & Running Instructions

### Prerequisites
* AWS CLI installed and configured with appropriate permissions.
* Python 3.8+.

### Setup Virtual Environment
```bash
python3 -m venv myenv
source myenv/bin/activate
pip install -r requirements.txt
```
*(If boto3 is not yet installed in your system python, run the above within your virtual environment).*

### Execution Flows

1. **Simulate / Run Upgrade Engine**:
   Edit the hardcoded configurations in `main.py` (lines 104-112) or pass arguments to the handler, then execute:
   ```bash
   python3 main.py
   ```

2. **Trigger Summary Reports Compiler**:
   ```bash
   python3 generate_summary.py
   ```
   This will output a visual markdown comparison report in `upgrade_reports/summary_report.md`.

3. **Emergency Restore (Rollback)**:
   Ensure `TARGET_DB` and `IS_AURORA_CLUSTER` are set correctly inside `doomsday.py`, then run:
   ```bash
   python3 doomsday.py
   ```
   *Type `ROLLBACK` when prompted to execute.*
