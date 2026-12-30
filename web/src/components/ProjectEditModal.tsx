import { useEffect, useRef } from "react";
import { useForm, Controller, type Resolver } from "react-hook-form";
import { z } from "zod";

function zodResolver<T extends z.ZodTypeAny>(schema: T): Resolver<z.infer<T>> {
  return (values) => {
    const result = schema.safeParse(values);
    if (result.success) return { values: result.data as z.infer<T>, errors: {} };
    const errors: Record<string, { type: string; message: string }> = {};
    for (const issue of result.error.issues) {
      const key = issue.path.join(".") || "root";
      errors[key] ??= { type: issue.code, message: issue.message };
    }
    return { values: {}, errors };
  };
}
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { updateProject, type Project, type ProjectUpdate } from "../lib/api";

const SPECIALISTS = ["security", "correctness", "performance", "style"] as const;
const THRESHOLDS = ["critical", "high", "medium", "low", "info"] as const;
const LOCALES = ["en", "fr"] as const;

const schema = z.object({
  enabled_specialists: z
    .array(z.enum(SPECIALISTS))
    .min(1, "At least one specialist must be enabled"),
  severity_threshold: z.enum(THRESHOLDS),
  review_output_locale: z.enum(LOCALES),
});

type FormValues = z.infer<typeof schema>;

type Props = {
  project: Project | null;
  onClose: () => void;
};

export function ProjectEditModal({ project, onClose }: Props) {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const dialogRef = useRef<HTMLDialogElement>(null);

  const {
    control,
    handleSubmit,
    reset,
    formState: { errors },
  } = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: {
      enabled_specialists: [],
      severity_threshold: "medium",
      review_output_locale: "en",
    },
  });

  useEffect(() => {
    if (project) {
      reset({
        enabled_specialists: project.enabled_specialists as FormValues["enabled_specialists"],
        severity_threshold: project.severity_threshold as FormValues["severity_threshold"],
        review_output_locale: project.review_output_locale as FormValues["review_output_locale"],
      });
    }
  }, [project, reset]);

  const { mutate, isPending } = useMutation({
    mutationFn: ({ id, body }: { id: string; body: ProjectUpdate }) => updateProject(id, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["projects"] });
      onClose();
    },
  });

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (project) {
      dialog.showModal();
    } else {
      dialog.close();
    }
  }, [project]);

  if (!project) return null;

  const onSubmit = (values: FormValues) => {
    mutate({ id: project.id, body: values });
  };

  const selectCls =
    "w-full bg-white border border-zinc-200 rounded-md px-3 py-2 text-sm text-zinc-950 focus:outline-none focus:border-zinc-400 transition-colors appearance-none cursor-pointer";

  return (
    <dialog
      ref={dialogRef}
      onCancel={onClose}
      className="fixed inset-0 z-50 m-auto w-full max-w-lg rounded-xl shadow-2xl overflow-hidden p-0 bg-white backdrop:bg-black/40 backdrop:backdrop-blur-sm"
      aria-label={t("settings.project.editTitle", { repo: project.github_repo_full_name })}
    >
      {/* Panel — dialog IS the panel */}
      <div className="bg-white rounded-xl overflow-hidden">

        {/* Header */}
        <div className="px-6 py-4 border-b border-zinc-100 flex items-center gap-3">
          <div className="w-9 h-9 bg-zinc-50 border border-zinc-200 rounded-md flex items-center justify-center flex-shrink-0">
            <span className="material-symbols-outlined text-zinc-400 text-[20px]">code_blocks</span>
          </div>
          <div className="flex-1 min-w-0">
            <p className="text-sm font-semibold text-zinc-950 tracking-tight truncate">
              {project.github_repo_full_name.split("/")[1]}
            </p>
            <p className="text-xs text-zinc-400 font-mono truncate">{project.github_repo_full_name}</p>
          </div>
          <button type="button" onClick={onClose} className="text-zinc-400 hover:text-zinc-600 transition-colors">
            <span className="material-symbols-outlined text-[20px]">close</span>
          </button>
        </div>

        {/* Body */}
        <form onSubmit={(event) => void handleSubmit(onSubmit)(event)}>
          <div className="px-6 py-6 space-y-6">

            {/* Specialists */}
            <div>
              <p className="text-xs font-medium text-zinc-500 uppercase tracking-wider mb-3">
                {t("settings.project.specialists")}
              </p>
              <Controller
                name="enabled_specialists"
                control={control}
                render={({ field }) => (
                  <div className="flex flex-wrap gap-2">
                    {SPECIALISTS.map((s) => {
                      const active = field.value.includes(s);
                      return (
                        <button
                          key={s}
                          type="button"
                          onClick={() => {
                            const next = active
                              ? field.value.filter((x) => x !== s)
                              : [...field.value, s];
                            field.onChange(next);
                          }}
                          className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md text-xs font-medium border transition-colors ${
                            active
                              ? "bg-zinc-950 text-white border-zinc-950"
                              : "bg-white text-zinc-500 border-zinc-200 hover:border-zinc-400 hover:text-zinc-950"
                          }`}
                        >
                          {active && (
                            <span className="material-symbols-outlined text-[14px]" style={{ fontVariationSettings: "'FILL' 1" }}>
                              check
                            </span>
                          )}
                          {t(`settings.specialists.${s}`)}
                        </button>
                      );
                    })}
                  </div>
                )}
              />
              {errors.enabled_specialists && (
                <p className="mt-1.5 text-xs text-red-500">{errors.enabled_specialists.message}</p>
              )}
            </div>

            {/* Threshold + Locale */}
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-5">
              <div>
                <label className="text-xs font-medium text-zinc-500 uppercase tracking-wider block mb-2">
                  {t("settings.project.threshold")}
                </label>
                <div className="relative">
                  <Controller
                    name="severity_threshold"
                    control={control}
                    render={({ field }) => (
                      <select {...field} className={selectCls}>
                        {THRESHOLDS.map((v) => (
                          <option key={v} value={v}>{t(`settings.threshold.${v}`)}</option>
                        ))}
                      </select>
                    )}
                  />
                  <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 material-symbols-outlined text-zinc-400 text-[16px]">
                    expand_more
                  </span>
                </div>
              </div>

              <div>
                <label className="text-xs font-medium text-zinc-500 uppercase tracking-wider block mb-2">
                  {t("settings.project.locale")}
                </label>
                <div className="relative">
                  <Controller
                    name="review_output_locale"
                    control={control}
                    render={({ field }) => (
                      <select {...field} className={selectCls}>
                        {LOCALES.map((v) => (
                          <option key={v} value={v}>{t(`settings.locale.${v}`)}</option>
                        ))}
                      </select>
                    )}
                  />
                  <span className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 material-symbols-outlined text-zinc-400 text-[16px]">
                    expand_more
                  </span>
                </div>
              </div>
            </div>
          </div>

          {/* Footer */}
          <div className="px-6 py-4 border-t border-zinc-100 flex items-center justify-end gap-3">
            <button
              type="button"
              onClick={onClose}
              className="text-xs font-semibold text-zinc-500 hover:text-zinc-950 transition-colors px-4 py-2"
            >
              {t("common.back")}
            </button>
            <button
              type="submit"
              disabled={isPending}
              className="inline-flex items-center gap-2 bg-zinc-950 text-white text-xs font-semibold px-4 py-2 rounded-md hover:bg-zinc-800 transition-colors disabled:opacity-40 disabled:cursor-not-allowed"
            >
              {isPending && (
                <span className="material-symbols-outlined text-[14px] animate-spin">refresh</span>
              )}
              {isPending ? t("settings.project.saving") : t("settings.project.save")}
            </button>
          </div>
        </form>
      </div>
    </dialog>
  );
}
