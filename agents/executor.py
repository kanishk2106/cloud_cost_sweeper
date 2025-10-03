"""Executor Agent for safe autonomous cost optimization actions."""

import asyncio
import json
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional, Tuple
from dataclasses import dataclass
from enum import Enum

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .base_agent import BaseAgent


class ActionStatus(Enum):
    """Status of an action execution."""
    PENDING = "pending"
    APPROVED = "approved"
    EXECUTING = "executing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    NEEDS_APPROVAL = "needs_approval"


@dataclass
class ExecutionPlan:
    """Plan for executing an optimization action."""
    action_id: str
    resource_id: str
    action_type: str
    estimated_savings: float
    risk_level: str
    requires_approval: bool
    pre_checks: List[str]
    execution_steps: List[str]
    rollback_steps: List[str]
    simulation_mode: bool = True
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_id": self.action_id,
            "resource_id": self.resource_id,
            "action_type": self.action_type,
            "estimated_savings": self.estimated_savings,
            "risk_level": self.risk_level,
            "requires_approval": self.requires_approval,
            "pre_checks": self.pre_checks,
            "execution_steps": self.execution_steps,
            "rollback_steps": self.rollback_steps,
            "simulation_mode": self.simulation_mode
        }


@dataclass
class ActionResult:
    """Result of an action execution."""
    action_id: str
    status: ActionStatus
    started_at: datetime
    completed_at: Optional[datetime]
    actual_savings: Optional[float]
    error_message: Optional[str]
    rollback_performed: bool = False
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_id": self.action_id,
            "status": self.status.value,
            "started_at": self.started_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "actual_savings": self.actual_savings,
            "error_message": self.error_message,
            "rollback_performed": self.rollback_performed
        }


class ExecutorAgent(BaseAgent):
    """Agent for executing safe cost optimization actions autonomously."""
    
    def __init__(
        self,
        agent_id: str = "executor_agent",
        simulation_mode: bool = True,
        approval_required_threshold: float = 50.0,  # $50/month
        **kwargs
    ):
        super().__init__(agent_id, **kwargs)
        self.simulation_mode = simulation_mode
        self.approval_required_threshold = approval_required_threshold
        self.aws_session = None
        self._initialize_aws_session()
        
        # Track pending approvals
        self.pending_approvals: Dict[str, ExecutionPlan] = {}
        self.active_executions: Dict[str, ExecutionPlan] = {}
    
    def _initialize_aws_session(self) -> None:
        """Initialize AWS session."""
        try:
            self.aws_session = boto3.Session()
            # Test connection
            ec2 = self.aws_session.client('ec2')
            ec2.describe_regions()
            self.logger.info("AWS session initialized for executor", simulation_mode=self.simulation_mode)
        except Exception as e:
            self.logger.error("Failed to initialize AWS session", error=str(e))
            self.aws_session = None
    
    async def execute(self, recommendations: List[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Execute safe optimization actions from recommendations."""
        if not recommendations:
            recommendations = kwargs.get("recommendations", [])
        
        if not recommendations:
            return {"message": "No recommendations provided"}
        
        self.logger.info("Processing recommendations for execution", count=len(recommendations))
        
        safe_plans: List[ExecutionPlan] = []
        risky_plans: List[ExecutionPlan] = []
        approvals_needed = 0
        
        for rec in recommendations:
            plan = self._create_execution_plan(rec)
            if plan.requires_approval:
                approvals_needed += 1
                self.pending_approvals[plan.action_id] = plan
                self.logger.info("Action requires approval", action_id=plan.action_id, savings=plan.estimated_savings)
                continue
            
            if plan.risk_level == "safe":
                safe_plans.append(plan)
            else:
                risky_plans.append(plan)
        
        # Execute safe plans immediately
        executed_results = []
        if safe_plans:
            executed_results = await self._execute_safe_actions(safe_plans)
        
        # Risky plans might require additional approvals or scheduling
        for plan in risky_plans:
            self.pending_approvals[plan.action_id] = plan
            approvals_needed += 1
        
        total_savings = sum(result.get("actual_savings", 0) for result in executed_results)
        
        self.memory.append_to_history("executions", {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "executed": [plan.to_dict() for plan in safe_plans],
            "pending_approvals": [plan.to_dict() for plan in self.pending_approvals.values()],
            "results": executed_results,
            "total_savings": total_savings
        })
        
        return {
            "executed_actions": executed_results,
            "pending_approvals": len(self.pending_approvals),
            "total_savings": total_savings,
            "message": f"Executed {len(executed_results)} actions, {approvals_needed} pending approvals"
        }
    
    def _create_execution_plan(self, recommendation: Dict[str, Any]) -> ExecutionPlan:
        """Convert a recommendation into an executable plan."""
        action_id = f"action_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{len(self.active_executions)}"
        
        risk_level = recommendation.get("risk_level", "safe")
        estimated_savings = recommendation.get("est_monthly_savings", 0)
        requires_approval = (
            risk_level != "safe" or
            estimated_savings >= self.approval_required_threshold
        )
        
        return ExecutionPlan(
            action_id=action_id,
            resource_id=recommendation.get("resource_id", "unknown"),
            action_type=recommendation.get("recommended_action", "unknown_action"),
            estimated_savings=estimated_savings,
            risk_level=risk_level,
            requires_approval=requires_approval,
            pre_checks=recommendation.get("pre_checks", []),
            execution_steps=recommendation.get("execution_steps", []),
            rollback_steps=recommendation.get("rollback_steps", []),
            simulation_mode=self.simulation_mode
        )
    
    async def _execute_safe_actions(self, plans: List[ExecutionPlan]) -> List[Dict[str, Any]]:
        """Execute safe actions that don't require approval."""
        results = []
        
        for plan in plans:
            result = await self._execute_plan(plan)
            results.append(result)
        
        return results
    
    async def _execute_plan(self, plan: ExecutionPlan) -> Dict[str, Any]:
        """Execute a single action plan."""
        result = ActionResult(
            action_id=plan.action_id,
            status=ActionStatus.EXECUTING,
            started_at=datetime.now(timezone.utc),
            completed_at=None,
            actual_savings=None,
            error_message=None
        )
        
        try:
            self.logger.info("Executing action plan", action_id=plan.action_id, type=plan.action_type, simulation=plan.simulation_mode)
            
            # Perform pre-checks
            pre_check_results = await self._perform_pre_checks(plan)
            if not pre_check_results["all_passed"]:
                result.status = ActionStatus.FAILED
                result.error_message = f"Pre-checks failed: {pre_check_results['failures']}"
                result.completed_at = datetime.now(timezone.utc)
                return result.to_dict()
            
            # Execute the action
            if plan.simulation_mode:
                execution_result = await self._simulate_action(plan)
            else:
                execution_result = await self._perform_real_action(plan)
            
            if execution_result["success"]:
                result.status = ActionStatus.COMPLETED
                result.actual_savings = execution_result.get("savings", plan.estimated_savings)
            else:
                result.status = ActionStatus.FAILED
                result.error_message = execution_result.get("error")
                
                # Attempt rollback if needed
                if execution_result.get("needs_rollback"):
                    rollback_result = await self._perform_rollback(plan)
                    result.rollback_performed = rollback_result["success"]
            
            result.completed_at = datetime.now(timezone.utc)
            
            # Store action history
            self.memory.append_to_history("action_results", result.to_dict())
            
        except Exception as e:
            result.status = ActionStatus.FAILED
            result.error_message = str(e)
            result.completed_at = datetime.now(timezone.utc)
            self.logger.error("Action execution failed", action_id=plan.action_id, error=str(e))
        
        return result.to_dict()
    
    async def _perform_pre_checks(self, plan: ExecutionPlan) -> Dict[str, Any]:
        """Perform pre-execution safety checks."""
        self.logger.info("Performing pre-checks", action_id=plan.action_id)
        
        results = {"all_passed": True, "failures": [], "checks": []}
        
        try:
            if plan.action_type == "delete_unattached_volume":
                # Check if volume is really unattached
                ec2 = self.aws_session.client('ec2')
                try:
                    response = ec2.describe_volumes(VolumeIds=[plan.resource_id])
                    volume = response['Volumes'][0]
                    attachments = volume.get('Attachments', [])
                    
                    if attachments:
                        results["all_passed"] = False
                        results["failures"].append("Volume has attachments")
                    else:
                        results["checks"].append("Volume confirmed unattached")
                        
                        # Check volume age
                        create_time = volume.get('CreateTime')
                        if create_time:
                            age_days = (datetime.now(timezone.utc) - create_time).days
                            if age_days < 7:  # Less than 7 days old
                                results["all_passed"] = False
                                results["failures"].append(f"Volume too new ({age_days} days)")
                            else:
                                results["checks"].append(f"Volume age acceptable ({age_days} days)")
                        
                except Exception as e:
                    results["all_passed"] = False
                    results["failures"].append(f"Failed to verify volume: {str(e)}")
            
            elif plan.action_type == "release_elastic_ip":
                # Check if IP is truly unassociated
                ec2 = self.aws_session.client('ec2')
                try:
                    response = ec2.describe_addresses(PublicIps=[plan.resource_id])
                    address = response['Addresses'][0]
                    
                    if address.get('AssociationId'):
                        results["all_passed"] = False
                        results["failures"].append("Elastic IP is associated")
                    else:
                        results["checks"].append("Elastic IP confirmed unassociated")
                        
                except Exception as e:
                    results["all_passed"] = False
                    results["failures"].append(f"Failed to verify Elastic IP: {str(e)}")
            
            elif plan.action_type == "add_s3_lifecycle":
                s3 = self.aws_session.client('s3')
                bucket_name = plan.resource_id
                try:
                    s3.get_bucket_versioning(Bucket=bucket_name)
                    results["checks"].append("Bucket reachable")
                except Exception as e:
                    results["all_passed"] = False
                    results["failures"].append(f"Bucket unreachable: {str(e)}")
            
        except Exception as e:
            results["all_passed"] = False
            results["failures"].append(f"Pre-check exception: {str(e)}")
        
        return results
    
    async def _perform_real_action(self, plan: ExecutionPlan) -> Dict[str, Any]:
        """Perform the actual AWS action."""
        self.logger.warning("Real action execution", action_id=plan.action_id, type=plan.action_type)
        
        try:
            if plan.action_type == "delete_unattached_volume":
                ec2 = self.aws_session.client('ec2')
                ec2.delete_volume(VolumeId=plan.resource_id)
                return {"success": True, "savings": plan.estimated_savings}
            
            elif plan.action_type == "release_elastic_ip":
                ec2 = self.aws_session.client('ec2')
                ec2.release_address(PublicIp=plan.resource_id)
                return {"success": True, "savings": plan.estimated_savings}
            
            elif plan.action_type == "add_s3_lifecycle":
                s3 = self.aws_session.client('s3')
                lifecycle_config = {
                    'Rules': [
                        {
                            'ID': 'CostOptimizationLifecycleRule',
                            'Status': 'Enabled',
                            'Filter': {'Prefix': ''},
                            'Transitions': [
                                {'Days': 30, 'StorageClass': 'STANDARD_IA'},
                                {'Days': 90, 'StorageClass': 'GLACIER'}
                            ],
                            'NoncurrentVersionTransitions': [
                                {'NoncurrentDays': 30, 'StorageClass': 'STANDARD_IA'}
                            ],
                            'Expiration': {'Days': 365}
                        }
                    ]
                }
                s3.put_bucket_lifecycle_configuration(
                    Bucket=plan.resource_id,
                    LifecycleConfiguration=lifecycle_config
                )
                return {"success": True, "savings": plan.estimated_savings}
            
            else:
                return {"success": False, "error": f"Unknown action type: {plan.action_type}"}
        
        except ClientError as e:
            error_code = e.response['Error']['Code']
            if error_code == 'AccessDenied':
                return {"success": False, "error": "AWS access denied", "needs_rollback": False}
            return {"success": False, "error": str(e), "needs_rollback": False}
        except Exception as e:
            return {"success": False, "error": str(e), "needs_rollback": False}
    
    async def _simulate_action(self, plan: ExecutionPlan) -> Dict[str, Any]:
        """Simulate action execution without making changes."""
        await asyncio.sleep(0.5)
        return {
            "success": True,
            "savings": plan.estimated_savings,
            "simulation": True,
            "message": "Simulated execution"
        }
    
    async def _perform_rollback(self, plan: ExecutionPlan) -> Dict[str, Any]:
        """Attempt to rollback an action if needed."""
        self.logger.warning("Attempting rollback", action_id=plan.action_id)
        
        try:
            if plan.action_type == "delete_unattached_volume":
                ec2 = self.aws_session.client('ec2')
                # For rollback, we would need snapshot ID, so this is limited
                return {"success": False, "error": "Rollback not supported for volume deletion"}
            
            elif plan.action_type == "add_s3_lifecycle":
                s3 = self.aws_session.client('s3')
                s3.delete_bucket_lifecycle(Bucket=plan.resource_id)
                return {"success": True}
            
        except Exception as e:
            return {"success": False, "error": str(e)}
        
        return {"success": False, "error": "Rollback not implemented"}
    
    async def approve_action(self, action_id: str, approved: bool) -> Dict[str, Any]:
        """Approve or reject an action requiring approval."""
        if action_id not in self.pending_approvals:
            return {"error": "Action not found"}
        
        plan = self.pending_approvals.pop(action_id)
        
        if not approved:
            self.logger.info("Action rejected", action_id=action_id)
            return {"status": "rejected"}
        
        plan.simulation_mode = self.simulation_mode
        result = await self._execute_plan(plan)
        return result
    
    def get_pending_approvals(self) -> List[Dict[str, Any]]:
        """Get list of actions pending approval."""
        return [plan.to_dict() for plan in self.pending_approvals.values()]
    
    async def set_simulation_mode(self, enabled: bool) -> None:
        """Update simulation mode for the executor."""
        self.simulation_mode = enabled
        self.logger.info("Simulation mode updated", enabled=enabled)
