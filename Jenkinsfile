pipeline {
    agent {
        label 'humming-node24'
    }

    options {
        disableConcurrentBuilds()
        timestamps()
    }

    parameters {
        choice(name: 'DEPLOY_MODE', choices: ['ENV_SYNC_ONLY', 'TRAEFIK', 'LEGACY_CLEANUP'],
               description: 'ENV_SYNC_ONLY syncs JSON environments (default); TRAEFIK deploys routes; LEGACY_CLEANUP removes safe legacy resources.')
        choice(name: 'ENV_SERVICE', choices: ['auth', 'catalog', 'ingestion', 'playback', 'library', 'all'],
               description: 'Service to sync in humming-dev; all explicitly selects all five services.')
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
            }
        }

        stage('Prepare GKE Tools') {
            steps {
                container('gcloud') {
                    sh '''
                        set -eu

                        export DEBIAN_FRONTEND=noninteractive

                        echo "Installing Kubernetes tools..."
                        apt-get update
                        apt-get install -y \
                          kubectl \
                          google-cloud-cli-gke-gcloud-auth-plugin \
                          jq \
                          python3

                        if [ "$DEPLOY_MODE" != ENV_SYNC_ONLY ]; then
                            echo "Connecting to Humming GKE cluster..."
                            gcloud container clusters get-credentials \
                              humming-cluster \
                              --region=asia-south1 \
                              --project=project-3ae33600-7198-48d4-a61

                            echo "Verifying Kubernetes connection..."
                            kubectl config current-context
                        fi
                    '''
                }
            }
        }

        stage('Validate Configuration') {
            when { expression { params.DEPLOY_MODE == 'TRAEFIK' } }
            steps {
                container('gcloud') {
                    sh '''
                        echo "Checking JSON validators..."
                        command -v python3 || true
                        command -v jq || true
                        command -v node || true
                    '''
                    sh '''
                        set -eu

                        echo "Validating Traefik JSON manifests..."

                        for file in \
                          kubernetes/traefik/*-route.json \
                          kubernetes/traefik/*-routes.json \
                          kubernetes/traefik/*-middleware.json; do

                            [ -f "$file" ] || continue

                            echo "Checking $file"
                            jq empty "$file"
                        done

                        echo "Validation completed."
                    '''
                }
            }
        }

        stage('Validate Environment Files') {
            when { expression { params.DEPLOY_MODE == 'ENV_SYNC_ONLY' } }
            steps {
                container('gcloud') {
                    sh '''
                        set +x
                        set -eu
                        python3 -u scripts/sync_service_env.py validate --service "$ENV_SERVICE"
                    '''
                }
            }
        }

        stage('Approve Deployment') {
            when { expression { params.DEPLOY_MODE == 'TRAEFIK' } }
            steps {
                input message: 'Deploy Humming Traefik routes to GKE?',
                      ok: 'Deploy'
            }
        }

        stage('Deploy Traefik Routes') {
            when { expression { params.DEPLOY_MODE == 'TRAEFIK' } }
            steps {
                container('gcloud') {
                    sh '''
                        set -eu

                        for file in \
                          kubernetes/traefik/*-middleware.json \
                          kubernetes/traefik/*-route.json \
                          kubernetes/traefik/*-routes.json; do

                            [ -f "$file" ] || continue

                            echo "Applying $file"
                            kubectl apply -f "$file"
                        done
                    '''
                }
            }
        }

        stage('Verify Deployment') {
            when { expression { params.DEPLOY_MODE == 'TRAEFIK' } }
            steps {
                container('gcloud') {
                    sh '''
                        kubectl get ingressroutes,middlewares \
                          -n jenkins
                    '''
                }
            }
        }

        stage('Preflight Environment Sync') {
            when { expression { params.DEPLOY_MODE == 'ENV_SYNC_ONLY' } }
            steps {
                container('gcloud') {
                    sh '''
                        set +x
                        set -eu
                        # Use kubectl's in-cluster credentials from this agent pod.
                        unset KUBERNETES_MASTER
                        export KUBECONFIG=/dev/null
                        python3 -u scripts/sync_service_env.py preflight --service "$ENV_SERVICE"
                    '''
                }
            }
        }

        stage('Manage Service Environments') {
            when { expression { params.DEPLOY_MODE == 'ENV_SYNC_ONLY' } }
            steps {
                container('gcloud') {
                    sh '''
                        set +x
                        set -eu
                        unset KUBERNETES_MASTER
                        export KUBECONFIG=/dev/null
                        python3 -u scripts/sync_service_env.py sync --service "$ENV_SERVICE"
                    '''
                }
            }
        }

        stage('Cleanup Legacy Environments') {
            when { expression { params.DEPLOY_MODE == 'LEGACY_CLEANUP' } }
            steps {
                input message: 'Verify all five JSON environment migrations and healthy rollouts, then inspect and clean named legacy resources?',
                      ok: 'Run guarded cleanup'
                container('gcloud') {
                    sh '''
                        set +x
                        set -eu
                        python3 -u scripts/cleanup_legacy_env.py
                    '''
                }
            }
        }
    }
}
