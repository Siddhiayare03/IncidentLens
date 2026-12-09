{{/*
Reusable template snippets. Files starting with "_" produce no Kubernetes objects.
*/}}

{{/* The resource name: the release name, e.g. "orders". */}}
{{- define "incidentlens-service.name" -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Labels that identify the pods. Used by the Deployment and Service selectors, so they must never change. */}}
{{- define "incidentlens-service.selectorLabels" -}}
app.kubernetes.io/name: {{ include "incidentlens-service.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* Standard labels added to every object. Prometheus and Argo CD use these later. */}}
{{- define "incidentlens-service.labels" -}}
{{ include "incidentlens-service.selectorLabels" . }}
app.kubernetes.io/part-of: incidentlens
app.kubernetes.io/version: {{ include "incidentlens-service.imageTag" . | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* The image tag: values image.tag, or the chart's appVersion if empty. */}}
{{- define "incidentlens-service.imageTag" -}}
{{- .Values.image.tag | default .Chart.AppVersion -}}
{{- end -}}

{{/* The container's environment: plain values from .Values.env, secrets from .Values.secretEnv. */}}
{{- define "incidentlens-service.env" -}}
{{- if or .Values.env .Values.secretEnv -}}
env:
{{- range $name, $value := .Values.env }}
  - name: {{ $name }}
    value: {{ $value | quote }}
{{- end }}
{{- range $name, $ref := .Values.secretEnv }}
  - name: {{ $name }}
    valueFrom:
      secretKeyRef:
        name: {{ required (printf "secretEnv.%s.secretName is required" $name) $ref.secretName }}
        key: {{ required (printf "secretEnv.%s.key is required" $name) $ref.key }}
        {{- if $ref.optional }}
        optional: true
        {{- end }}
{{- end }}
{{- end -}}
{{- end -}}
