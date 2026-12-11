import * as React from "react"
import { cva, type VariantProps } from "class-variance-authority"
import { Slot } from "radix-ui"
import { cn } from "@/lib/utils"

const buttonVariants = cva(
  "inline-flex shrink-0 items-center justify-center gap-1.5 rounded-[10px] text-[13.5px] font-semibold whitespace-nowrap transition-[background-color,border-color,color,opacity,transform] duration-150 outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-45 [&_svg]:pointer-events-none [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default:
          "border-0 bg-tone-blue-solid text-white hover:opacity-92 active:scale-[0.985]",
        destructive:
          "border-0 bg-tone-red-solid text-white hover:opacity-92 active:scale-[0.985]",
        outline:
          "border border-hairline bg-surface font-medium text-foreground hover:border-strong hover:bg-surface-hover",
        secondary:
          "border border-hairline bg-surface text-[13px] font-medium text-foreground hover:border-strong hover:bg-surface-hover",
        ghost:
          "border-0 bg-transparent font-medium text-text-secondary hover:bg-surface-hover hover:text-foreground",
        link: "border-0 bg-transparent p-0 text-tone-blue underline-offset-4 hover:underline",
      },
      size: {
        default: "px-4 py-2",
        xs: "h-6 gap-1 rounded-[8px] px-2 text-xs",
        sm: "px-[13px] py-[7px] text-[13px]",
        lg: "h-10 px-6",
        icon: "size-8 rounded-[9px] border border-hairline bg-surface p-0 text-text-secondary hover:border-strong hover:text-foreground",
        "icon-xs": "size-6 rounded-[7px] p-0",
        "icon-sm": "size-8 rounded-[9px] p-0",
        "icon-lg": "size-9 rounded-[9px] p-0",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  }
)

function Button({
  className,
  variant = "default",
  size = "default",
  asChild = false,
  ...props
}: React.ComponentProps<"button"> &
  VariantProps<typeof buttonVariants> & {
    asChild?: boolean
  }) {
  const Comp = asChild ? Slot.Root : "button"

  return (
    <Comp
      data-slot="button"
      data-variant={variant}
      data-size={size}
      className={cn(buttonVariants({ variant, size, className }))}
      {...props}
    />
  )
}

export { Button, buttonVariants }
