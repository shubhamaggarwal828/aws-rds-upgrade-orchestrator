import boto3
from botocore.exceptions import ClientError
import datetime

class AWSClient:
    """Wraps boto3 calls to keep AWS logic isolated."""
    def __init__(self, region_name=None):
        # Create a session. If region_name is None, Boto3 automatically uses 
        # your AWS CLI default region or the AWS_DEFAULT_REGION environment variable.
        session = boto3.Session(region_name=region_name)
        
        self.region = session.region_name
        if not self.region:
            raise ValueError("\n[FATAL ERROR] No AWS region found! Please configure your AWS CLI or pass a region explicitly.")
            
        print(f"[*] AWS Session established in region: {self.region}")
        
        self.rds = session.client('rds')
        self.app_autoscaling = session.client('application-autoscaling')
        self.cloudwatch = session.client('cloudwatch')

    def get_cluster(self, identifier):
        try:
            return self.rds.describe_db_clusters(DBClusterIdentifier=identifier)['DBClusters'][0]
        except ClientError as e:
            if e.response['Error']['Code'] == 'DBClusterNotFoundFault':
                return None
            raise

    def get_instance(self, identifier):
        try:
            return self.rds.describe_db_instances(DBInstanceIdentifier=identifier)['DBInstances'][0]
        except ClientError as e:
            if e.response['Error']['Code'] == 'DBInstanceNotFoundFault':
                return None
            raise

    def get_pg_family(self, pg_name, is_cluster=False):
        if is_cluster:
            res = self.rds.describe_db_cluster_parameter_groups(DBClusterParameterGroupName=pg_name)
            return res['DBClusterParameterGroups'][0]['DBParameterGroupFamily']
        else:
            res = self.rds.describe_db_parameter_groups(DBParameterGroupName=pg_name)
            return res['DBParameterGroups'][0]['DBParameterGroupFamily']

    def get_engine_versions(self, engine, version=None):
        if version:
            return self.rds.describe_db_engine_versions(Engine=engine, EngineVersion=version)['DBEngineVersions'][0]
        return self.rds.describe_db_engine_versions(Engine=engine)['DBEngineVersions']

    def get_instance_pg_family_for_version(self, engine, version):
        """Returns the instance-level DB parameter group family for an Aurora engine+version.
        
        Aurora cluster PG families (e.g. 'aurora-postgresql16') differ from instance PG
        families in some representations. This fetches the canonical instance family directly
        from the describe_db_engine_versions API so we always pass the correct family when
        creating instance-level parameter groups.
        """
        # For Aurora, the instance family is fetched via the engine without the '-cluster' suffix
        instance_engine = engine.replace('-cluster', '') if '-cluster' in engine else engine
        result = self.rds.describe_db_engine_versions(
            Engine=instance_engine, EngineVersion=version
        )['DBEngineVersions']
        if not result:
            raise ValueError(f"Could not resolve instance PG family for {instance_engine} {version}")
        return result[0]['DBParameterGroupFamily']


    def get_runtime_parameter_value(self, pg_name, param_name, is_cluster=False):
        """Reads the live, in-effect value of a parameter from the parameter group.
        
        A parameter set with ApplyMethod='pending-reboot' will still show its OLD value
        here until the instance is rebooted. This is the key check before triggering B/G —
        if the value is still the default (not '1'), the reboot hasn't taken effect yet.
        """
        paginator = self.rds.get_paginator(
            'describe_db_cluster_parameters' if is_cluster else 'describe_db_parameters'
        )
        kwargs = {'DBClusterParameterGroupName': pg_name} if is_cluster else {'DBParameterGroupName': pg_name}
        for page in paginator.paginate(**kwargs):
            for p in page['Parameters']:
                if p['ParameterName'] == param_name:
                    return p.get('ParameterValue')
        return None

    def check_parameter_exists(self, pg_name, param_name, is_cluster=False):
        paginator = self.rds.get_paginator(
            'describe_db_cluster_parameters' if is_cluster else 'describe_db_parameters'
        )
        kwargs = {'DBClusterParameterGroupName': pg_name} if is_cluster else {'DBParameterGroupName': pg_name}
        
        for page in paginator.paginate(**kwargs):
            if any(p['ParameterName'] == param_name for p in page['Parameters']):
                return True
        return False

    def modify_parameters(self, pg_name, parameters, is_cluster=False):
        if is_cluster:
            self.rds.modify_db_cluster_parameter_group(DBClusterParameterGroupName=pg_name, Parameters=parameters)
        else:
            self.rds.modify_db_parameter_group(DBParameterGroupName=pg_name, Parameters=parameters)

    def create_parameter_group(self, pg_name, family, description, is_cluster=False):
        try:
            if is_cluster:
                self.rds.create_db_cluster_parameter_group(DBClusterParameterGroupName=pg_name, DBParameterGroupFamily=family, Description=description)
            else:
                self.rds.create_db_parameter_group(DBParameterGroupName=pg_name, DBParameterGroupFamily=family, Description=description)
            return True
        except ClientError as e:
            if e.response['Error']['Code'] == 'DBParameterGroupAlreadyExistsFault':
                return False
            raise
            
    def attach_parameter_group(self, identifier, pg_name, is_cluster=False):
        if is_cluster:
            self.rds.modify_db_cluster(
                DBClusterIdentifier=identifier,
                DBClusterParameterGroupName=pg_name,
                ApplyImmediately=True
            )
        else:
            # ApplyImmediately=True ensures the PG association is reflected in
            # describe_db_instances immediately so downstream checks and the B/G
            # API call see the correct custom PG, not the stale default.
            self.rds.modify_db_instance(
                DBInstanceIdentifier=identifier,
                DBParameterGroupName=pg_name,
                ApplyImmediately=True
            )

    # --- METHODS FOR AURORA REBOOTS & PRE-FLIGHT CHECKS ---
    def get_cluster_members(self, cluster_identifier):
        """Returns a list of all DB instances (Writer and Readers) in an Aurora Cluster."""
        try:
            cluster = self.rds.describe_db_clusters(DBClusterIdentifier=cluster_identifier)['DBClusters'][0]
            return cluster.get('DBClusterMembers', [])
        except self.rds.exceptions.DBClusterNotFoundFault:
            return []

    def reboot_instance(self, instance_identifier):
        """Issues a reboot command to a specific DB instance."""
        try:
            self.rds.reboot_db_instance(DBInstanceIdentifier=instance_identifier)
            return True
        except Exception as e:
            print(f"  [!] Failed to reboot {instance_identifier}: {e}")
            return False

    def get_scaling_policies(self, identifier):
        """Fetches the Application Auto Scaling targets and policies for an Aurora cluster."""
        resource_id = f"cluster:{identifier}"
        try:
            targets = self.app_autoscaling.describe_scalable_targets(
                ServiceNamespace='rds',
                ResourceIds=[resource_id]
            ).get('ScalableTargets', [])

            if not targets:
                return None # No scaling configured

            policies = self.app_autoscaling.describe_scaling_policies(
                ServiceNamespace='rds',
                ResourceId=resource_id
            ).get('ScalingPolicies', [])

            return {"targets": targets, "policies": policies}
        except ClientError as e:
            print(f"  [!] Warning: Could not fetch scaling policies: {e}")
            return None
# --- SNAPSHOT METHODS ---
    def create_instance_snapshot(self, instance_identifier, snapshot_identifier):
        try:
            self.rds.create_db_snapshot(
                DBSnapshotIdentifier=snapshot_identifier,
                DBInstanceIdentifier=instance_identifier
            )
            return True
        except ClientError as e:
            print(f"  [!] Failed to create instance snapshot: {e}")
            return False

    def create_cluster_snapshot(self, cluster_identifier, snapshot_identifier):
        try:
            self.rds.create_db_cluster_snapshot(
                DBClusterSnapshotIdentifier=snapshot_identifier,
                DBClusterIdentifier=cluster_identifier
            )
            return True
        except ClientError as e:
            print(f"  [!] Failed to create cluster snapshot: {e}")
            return False

# --- BLUE/GREEN DEPLOYMENT METHODS ---
    def create_blue_green_deployment(self, source_arn, bg_name, target_version, target_pg_name, is_cluster):
        """Triggers the creation of the Blue/Green environment."""
        try:
            kwargs = {
                'BlueGreenDeploymentName': bg_name,
                'Source': source_arn,
                'TargetEngineVersion': str(target_version)
            }
            
            # AWS uses different parameter keys for clusters vs standard instances
            if is_cluster:
                kwargs['TargetDBClusterParameterGroupName'] = target_pg_name
            else:
                kwargs['TargetDBParameterGroupName'] = target_pg_name

            response = self.rds.create_blue_green_deployment(**kwargs)
            return response['BlueGreenDeployment']
        except ClientError as e:
            raise RuntimeError(f"AWS API Error during Blue/Green creation: {e}")

    def get_blue_green_deployment(self, bg_deployment_identifier):
        """Fetches the current status of a deployment."""
        try:
            response = self.rds.describe_blue_green_deployments(
                BlueGreenDeploymentIdentifier=bg_deployment_identifier
            )
            if response.get('BlueGreenDeployments'):
                return response['BlueGreenDeployments'][0]
            return None
        except ClientError as e:
            print(f"  [!] Failed to get deployment status: {e}")
            return None
    def delete_blue_green_deployment(self, bg_deployment_identifier, delete_target=False):
        """Deletes the Blue/Green deployment."""
        try:
            self.rds.delete_blue_green_deployment(
                BlueGreenDeploymentIdentifier=bg_deployment_identifier,
                DeleteTarget=delete_target
            )
            return True
        except ClientError as e:
            print(f"  [!] Failed to delete blue/green deployment {bg_deployment_identifier}: {e}")
            return False

# --- BLUE/GREEN HELPER METHODS ---
    def get_green_target_identifier(self, bg_id):
        """Extracts the dynamically generated Green cluster identifier from the deployment ARN."""
        deployment = self.get_blue_green_deployment(bg_id)
        if not deployment or 'Target' not in deployment:
            return None
        # Example ARN: arn:aws:rds:us-east-1:123456789012:cluster:database-1-green-abcde
        target_arn = deployment['Target']
        return target_arn.split(':')[-1]

    # --- AUTO-SCALING RESTORATION METHODS (PHASE 3) ---
    def register_scalable_target(self, resource_id, min_capacity, max_capacity):
        """Registers a Green Aurora cluster with the Auto-Scaling service."""
        try:
            self.app_autoscaling.register_scalable_target(
                ServiceNamespace='rds',
                ResourceId=resource_id,
                ScalableDimension='rds:cluster:ReadReplicaCount',
                MinCapacity=min_capacity,
                MaxCapacity=max_capacity
            )
            return True
        except ClientError as e:
            print(f"  [!] Failed to register scalable target: {e}")
            return False

    def put_scaling_policy(self, resource_id, policy_name, policy_type, target_tracking_config=None):
        """Dynamically attaches any scaling policy to the Green cluster."""
        try:
            kwargs = {
                'ServiceNamespace': 'rds',
                'ResourceId': resource_id,
                'ScalableDimension': 'rds:cluster:ReadReplicaCount',
                'PolicyName': policy_name,
                'PolicyType': policy_type
            }
            
            # Inject the exact configuration block captured from the source DB
            if target_tracking_config:
                kwargs['TargetTrackingScalingPolicyConfiguration'] = target_tracking_config

            self.app_autoscaling.put_scaling_policy(**kwargs)
            return True
        except ClientError as e:
            print(f"  [!] Failed to put scaling policy: {e}")
            return False
# --- SWITCHOVER METHODS (PHASE 4) ---
    def get_replica_lag(self, target_identifier, is_cluster):
        """Queries CloudWatch for the ReplicaLag of the Green environment."""
        dimension_name = 'DBClusterIdentifier' if is_cluster else 'DBInstanceIdentifier'
        
        try:
            response = self.cloudwatch.get_metric_statistics(
                Namespace='AWS/RDS',
                MetricName='ReplicaLag',
                Dimensions=[{'Name': dimension_name, 'Value': target_identifier}],
                StartTime=datetime.datetime.utcnow() - datetime.timedelta(minutes=5),
                EndTime=datetime.datetime.utcnow(),
                Period=60,
                Statistics=['Maximum']
            )
            
            datapoints = response.get('Datapoints', [])
            if not datapoints:
                return None # Metrics might still be warming up
                
            # Sort by timestamp and get the most recent lag value
            latest = sorted(datapoints, key=lambda x: x['Timestamp'])[-1]
            return latest['Maximum']
        except Exception as e:
            print(f"  [!] Warning: Could not fetch CloudWatch metrics: {e}")
            return None

    def switchover_deployment(self, bg_id, timeout_seconds=300):
        """Triggers the final switchover with a strict safety timeout."""
        try:
            response = self.rds.switchover_blue_green_deployment(
                BlueGreenDeploymentIdentifier=bg_id,
                SwitchoverTimeout=timeout_seconds
            )
            return True
        except ClientError as e:
            raise RuntimeError(f"Switchover API rejected the request: {e}")
    def stop_database(self, identifier, is_cluster):
        """Safely powers down the old database to save money."""
        try:
            if is_cluster:
                self.rds.stop_db_cluster(DBClusterIdentifier=identifier)
            else:
                self.rds.stop_db_instance(DBInstanceIdentifier=identifier)
            return True
        except ClientError as e:
            print(f"  [!] Failed to stop database '{identifier}': {e}")
            return False