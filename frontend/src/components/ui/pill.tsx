import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const pillVariants = cva(
  "inline-flex items-center gap-1.5 rounded-full font-semibold leading-[1.3] whitespace-nowrap",
  {
    variants: {
      tone: {
        green: "bg-tone-green-soft text-tone-green",
        blue: "bg-tone-blue-soft text-tone-blue",
        teal: "bg-tone-teal-soft text-tone-teal",
        purple: "bg-tone-purple-soft text-tone-purple",
        amber: "bg-tone-amber-soft text-tone-amber",
        red: "bg-tone-red-soft text-tone-red",
        gray: "bg-tone-gray-soft text-tone-gray",
      },
      size: {
        sm: "px-2 py-0.5 text-[11px]",
        md: "px-[9px] py-[3px] text-[12px]",
      },
    },
    defaultVariants: {
      tone: "gray",
      size: "md",
    },
  },
);

export type PillTone = NonNullable<VariantProps<typeof pillVariants>["tone"]>;

export interface PillProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof pillVariants> {}

export function Pill({ className, tone, size, ...props }: PillProps) {
  return (
    <span className={cn(pillVariants({ tone, size }), className)} {...props} />
  );
}
