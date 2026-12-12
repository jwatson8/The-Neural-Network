## Overview & Objectives

This document details the standard operating procedure for incident detection, escalation, communication, and rollback for the Neural Network Recommendation Service.

## Incident Response Plan

### 2.1. Incident Detections

**Monitoring Stack:** Real-time metrics are tracked via Prometheus and Grafana dashboards.

**Core Metrics Monitored:**
- Service Availability & Throughput (tracked via Kafka logs).
- Online Model Prediction Accuracy & Latency.
- Operating Costs (LLM API token costs & licensing fees).
- Data & Concept Drift.

**Automated Alerting:** Automated alert rules are configured to trigger whenever availability drops below threshold, error rates exceed set limits, or data drift occurs. Notifications are automatically routed to Teams Group Chats.


### 2.2 Team Roles & Responsibilities for Service Outages

- **Infrastructure & Deployment Lead (Jace):** Manages CI/CD pipelines, Docker container runtime, load balancer/router switches, and zero-downtime model version rollbacks.
- **Monitoring & Alerts Lead (Nathan):** Oversees Grafana/Prometheus dashboard health, inspects Kafka logs, and verifies alert delivery across communication channels.
- **Data & Experimentation Lead (Frank):** Assesses A/B testing impact, monitors licensing cost model performance, and evaluates data quality/drift metrics during incidents.
- **Incident Lead (Alvajoy):** Coordinates overall incident response, makes final decisions on rollback, and maintains stakeholder updates.

### 2.3 Team Roles & Responsibilities for Fairness, Security, and Ethical Crises

-**Fairness and Accountability (Nathan)**: Handles lead for emerging situations involving disparate outcomes in our service. Proactively investigates those challenges outside of crises.
-**Feedbacks and Cycles (Jace)**: Handles lead for emerging situations involving feedback loops in our ML service and architecture. Proactively investigates those challenges outside of crises.
-**Safety (Alvajoy)**: Handles lead for emerging situations involving safety issues and real world harms caused by our service. Proactively investigates those challenges outside of crises.
-**Security (Frank)**: Handles lead for emerging situations involving security threats and injections on our service. Proactively investigates those challenges outside of crises.

### 2.4 Incident Communication Protocol

**Internal Channel:** Emergency voice/text channel setup on team Discord/Slack for active troubleshooting.

**Status Updates:** Update incident status log every 15 minutes during active triage detailing current findings, actions taken, and next steps.

### 2.5 Rollback & Recovery Procedures

- **Model Switch Rollback:** Utilize the lightweight load balancer / router to instantly switch traffic from the faulty model version to the previous stable snapshot mapping (git_commit_sha).
- **Container Rollback:** Revert production deployments to the previous verified stable Docker container image stored in the repository registry.
- **Queue & Worker Clearing:** Flush or scale worker instances (e.g., cold-start backlog workers) to ensure queued requests process normally post-recovery.
- **Post-Recovery Verification:** Perform health checks on the recommendation endpoint to verify 200 OK status codes, normal latency, and valid prediction outputs.