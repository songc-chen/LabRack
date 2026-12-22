import * as React from "react";
import { Info } from "lucide-react";
import { Tooltip as TooltipPrimitive } from "radix-ui";
import { cn } from "@/lib/utils";

const TooltipProviderPresentContext = React.createContext(false);

export function TooltipProvider({
  delayDuration = 140,
  skipDelayDuration = 250,
  children,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Provider>) {
  return (
    <TooltipProviderPresentContext.Provider value={true}>
      <TooltipPrimitive.Provider
        delayDuration={delayDuration}
        skipDelayDuration={skipDelayDuration}
        {...props}
      >
        {children}
      </TooltipPrimitive.Provider>
    </TooltipProviderPresentContext.Provider>
  );
}

export function Tooltip({
  delayDuration = 140,
  children,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Root>) {
  const hasProvider = React.useContext(TooltipProviderPresentContext);
  const root = (
    <TooltipPrimitive.Root delayDuration={delayDuration} {...props}>
      {children}
    </TooltipPrimitive.Root>
  );
  if (!hasProvider) {
    return (
      <TooltipPrimitive.Provider delayDuration={delayDuration}>
        {root}
      </TooltipPrimitive.Provider>
    );
  }
  return root;
}

export const TooltipTrigger = TooltipPrimitive.Trigger;

export function TooltipContent({
  className,
  sideOffset = 6,
  children,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Content>) {
  return (
    <TooltipPrimitive.Portal>
      <TooltipPrimitive.Content
        sideOffset={sideOffset}
        className={cn(
          "z-50 max-w-[320px] rounded-[11px] border border-strong bg-surface px-3 py-2 text-[12px] leading-[1.5] font-normal text-foreground shadow-[var(--shadow-card-hover)] select-none",
          className,
        )}
        {...props}
      >
        {children}
      </TooltipPrimitive.Content>
    </TooltipPrimitive.Portal>
  );
}

export function SimpleTooltip({
  content,
  children,
  side = "top",
  align = "center",
  delayDuration = 140,
  contentClassName,
}: {
  content: React.ReactNode;
  children: React.ReactElement;
  side?: "top" | "right" | "bottom" | "left";
  align?: "start" | "center" | "end";
  delayDuration?: number;
  contentClassName?: string;
}) {
  if (!content) return children;
  return (
    <Tooltip delayDuration={delayDuration}>
      <TooltipTrigger asChild>{children}</TooltipTrigger>
      <TooltipContent side={side} align={align} className={contentClassName}>
        {content}
      </TooltipContent>
    </Tooltip>
  );
}

export function InfoTooltip({
  content,
  label,
  side = "top",
  align = "center",
  className,
  contentClassName,
}: {
  content: React.ReactNode;
  label?: string;
  side?: "top" | "right" | "bottom" | "left";
  align?: "start" | "center" | "end";
  className?: string;
  contentClassName?: string;
}) {
  return (
    <Tooltip delayDuration={140}>
      <TooltipTrigger asChild>
        <button
          type="button"
          aria-label={label ?? (typeof content === "string" ? content : "Info")}
          className={cn(
            "inline-flex size-5 shrink-0 items-center justify-center rounded-full border-0 bg-transparent text-text-tertiary transition-colors hover:bg-surface-hover hover:text-foreground",
            className,
          )}
        >
          <Info size={13.5} aria-hidden="true" />
        </button>
      </TooltipTrigger>
      <TooltipContent side={side} align={align} className={contentClassName}>
        {content}
      </TooltipContent>
    </Tooltip>
  );
}
