import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { orchestratorApi } from "../api/orchestrator";
import { runPollingInterval } from "../lib/format";
import type { ApplicationCreateRequest, ApplicationFilters, ApplicationPatchRequest, ExportRequest, ManualVacancyCreateRequest, RunCreateRequest, StatisticsRequest, VacancyFilters, VacancyUserStatePatchRequest } from "../types/api";

export function useDiagnosticsHealth() { return useQuery({ queryKey: ["diagnostics-health"], queryFn: orchestratorApi.getDiagnosticsHealth }); }
export function useDiagnosticRuns() { return useQuery({ queryKey: ["diagnostic-runs"], queryFn: () => orchestratorApi.getDiagnosticRuns() }); }
export function useDiagnosticRun(runId: string) { return useQuery({ queryKey: ["diagnostic-run", runId], queryFn: () => orchestratorApi.getDiagnosticRun(runId), enabled: Boolean(runId), refetchInterval: (query) => query.state.data?.run.status === "running" ? 15_000 : false }); }
export function useDiagnosticsConfig() { return useQuery({ queryKey: ["diagnostics-config"], queryFn: orchestratorApi.getDiagnosticsConfig }); }
export function useHHDiagnostic() { return useMutation({ mutationFn: orchestratorApi.runHHDiagnostic }); }

export function useSystemHealth() {
  return useQuery({ queryKey: ["system-health"], queryFn: orchestratorApi.getSystemHealth, refetchInterval: 30_000 });
}

export function useSearchProfiles() {
  return useQuery({ queryKey: ["search-profiles"], queryFn: orchestratorApi.getSearchProfiles });
}

export function useRuns(limit = 20, offset = 0) {
  return useQuery({ queryKey: ["runs", limit, offset], queryFn: () => orchestratorApi.getRuns(limit, offset) });
}

export function useRun(runId: string) {
  return useQuery({
    queryKey: ["run", runId],
    queryFn: () => orchestratorApi.getRun(runId),
    enabled: Boolean(runId),
    refetchInterval: (query) => runPollingInterval(query.state.data?.status)
  });
}

export function useCancelRun() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (runId: string) => orchestratorApi.cancelRun(runId),
    onSuccess: (run) => {
      queryClient.setQueryData(["run", run.run_id], run);
      queryClient.invalidateQueries({ queryKey: ["runs"] });
      queryClient.invalidateQueries({ queryKey: ["diagnostic-run", run.run_id] });
    }
  });
}

export function useVacancies(filters: VacancyFilters) {
  return useQuery({
    queryKey: ["vacancies", filters],
    queryFn: () => orchestratorApi.getVacancies(filters)
  });
}

export function useStatistics(request: StatisticsRequest) {
  const customRangeIsComplete = request.period !== "custom" || Boolean(request.date_from && request.date_to && request.date_from <= request.date_to);
  return useQuery({
    queryKey: ["statistics", request],
    queryFn: () => orchestratorApi.getStatistics(request),
    enabled: customRangeIsComplete
  });
}

export function useExportSchema() {
  return useQuery({ queryKey: ["export-schema"], queryFn: orchestratorApi.getExportSchema });
}

export function useDownloadVacancyExport() {
  return useMutation({ mutationFn: (payload: ExportRequest) => orchestratorApi.downloadVacancyExport(payload) });
}

export function useDownloadApplicationExport() {
  return useMutation({ mutationFn: (payload: ExportRequest) => orchestratorApi.downloadApplicationExport(payload) });
}

export function useVacancyDetail(presentationKey: string, searchTrack: "career" | "side_work" = "career") {
  return useQuery({
    queryKey: ["vacancy", presentationKey, searchTrack],
    queryFn: () => orchestratorApi.getVacancyDetail(presentationKey, searchTrack),
    enabled: Boolean(presentationKey)
  });
}

export function useDeleteVacancy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (presentationKey: string) => orchestratorApi.deleteVacancy(presentationKey),
    onSuccess: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ["vacancy"] }),
      queryClient.invalidateQueries({ queryKey: ["vacancies"] }),
      queryClient.invalidateQueries({ queryKey: ["statistics"] })
    ])
  });
}

export function useBulkDeleteVacancies() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (presentationKeys: string[]) => orchestratorApi.bulkDeleteVacancies(presentationKeys),
    onSuccess: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ["vacancy"] }),
      queryClient.invalidateQueries({ queryKey: ["vacancies"] }),
      queryClient.invalidateQueries({ queryKey: ["statistics"] })
    ])
  });
}

export function useCreateManualVacancy() {
  const queryClient = useQueryClient();
  return useMutation({ mutationFn: (payload: ManualVacancyCreateRequest) => orchestratorApi.createManualVacancy(payload), onSuccess: () => queryClient.invalidateQueries({ queryKey: ["vacancies"] }) });
}

export function useApplications(filters: ApplicationFilters) {
  return useQuery({ queryKey: ["applications", filters], queryFn: () => orchestratorApi.getApplications(filters) });
}

function useApplicationInvalidation() {
  const queryClient = useQueryClient();
  return () => Promise.all([
    queryClient.invalidateQueries({ queryKey: ["vacancy"] }),
    queryClient.invalidateQueries({ queryKey: ["vacancies"] }),
    queryClient.invalidateQueries({ queryKey: ["applications"] }),
    queryClient.invalidateQueries({ queryKey: ["statistics"] })
  ]);
}

export function useCreateApplication() {
  const invalidate = useApplicationInvalidation();
  return useMutation({
    mutationFn: ({ vacancyId, payload }: { vacancyId: number; payload: ApplicationCreateRequest }) => orchestratorApi.createApplication(vacancyId, payload),
    onSuccess: invalidate
  });
}

export function useUpdateApplication() {
  const invalidate = useApplicationInvalidation();
  return useMutation({
    mutationFn: ({ applicationId, payload }: { applicationId: number; payload: ApplicationPatchRequest }) => orchestratorApi.updateApplication(applicationId, payload),
    onSuccess: invalidate
  });
}

export function useDeleteApplication() {
  const invalidate = useApplicationInvalidation();
  return useMutation({ mutationFn: (applicationId: number) => orchestratorApi.deleteApplication(applicationId), onSuccess: invalidate });
}

export function useBulkDeleteApplications() {
  const invalidate = useApplicationInvalidation();
  return useMutation({ mutationFn: (applicationIds: number[]) => orchestratorApi.bulkDeleteApplications(applicationIds), onSuccess: invalidate });
}

export function useUpdateVacancyUserState() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ presentationKey, payload, searchTrack }: { presentationKey: string; payload: VacancyUserStatePatchRequest; searchTrack?: "career" | "side_work" }) => orchestratorApi.updateVacancyUserState(presentationKey, payload, searchTrack),
    onSuccess: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: ["vacancy"] }),
      queryClient.invalidateQueries({ queryKey: ["vacancies"] })
    ])
  });
}

export function useStartRun() {
  return useMutation({ mutationFn: (payload: RunCreateRequest) => orchestratorApi.startRun(payload) });
}
